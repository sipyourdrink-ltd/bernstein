"""Salvage uncommitted agent work before worktree cleanup.

When an agent fails, is killed, or its worktree is otherwise reaped while it
still has dirty state, ``git worktree remove --force`` silently discards the
work.  Diffs and untracked files are lost - not even ``git reflog`` can
recover them because no ref ever pointed at the work.

This module adds a lightweight pre-cleanup step that captures any dirty
state into a durable location *before* the worktree is removed:

1. The diff and the untracked files go to
   ``.sdd/runtime/salvage/<session-id>-<timestamp>/``. This copy decides: when
   it is not complete, it is discarded and the worktree stays as it is.
2. A ``salvage/<session-id>`` branch gets a WIP commit with every tracked
   modification + untracked file (except ``.gitignore`` matches). It is easy
   to inspect with ``git log`` / ``git diff`` and ``git checkout``.

Code that removes a directory under ``.sdd/worktrees`` does it through
:func:`remove_worktree`, which leaves the directory alone when something in it
cannot be saved.

``.sdd/`` is ignored by git, so neither step sees the runner log an agent
leaves in its worktree. :func:`preserve_runner_logs` copies that separately.

A failed step is logged and reported, not raised, so cleanup never stops the
orchestrator. It does stop the removal: a worktree whose changes could not be
read or saved completely stays where it is.

The measure is what git itself calls a change. Files that ``.gitignore``
matches go with a registered worktree, as they do in ``git worktree remove``.
Files that only our own exclude list hides are not among those: their owner never
asked git to ignore them.
"""

from __future__ import annotations

import base64
import contextlib
import filecmp
import glob
import itertools
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from urllib.request import url2pathname

from bernstein.core.git.agent_worktree import agent_git, contained_worktree
from bernstein.core.git.git_basic import run_git, run_git_z, tracked_files
from bernstein.core.git.own_files import is_own_file
from bernstein.core.git.worktree_claude_md import claude_md_origin

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping

    from bernstein.core.git.git_basic import GitResult, TrackedFiles

logger = logging.getLogger(__name__)

_SALVAGE_DIR_REL = ".sdd/runtime/salvage"
_AGENT_LOGS_DIR_REL = ".sdd/runtime/agent_logs"
_SALVAGE_BRANCH_PREFIX = "salvage/"
# Worktree branches are named ``agent/<session-id>`` (core/git/worktree.py:1066).
_AGENT_BRANCH_PREFIX = "agent/"
_SALVAGE_TIMEOUT_S = 30
# Deleting a large tree takes a while, and stopping halfway leaves half a worktree.
_REMOVAL_TIMEOUT_S = 300
# How often to save again when somebody keeps saving files in a worktree that has to go.
_REMOVAL_ATTEMPTS = 3
# A worktree is left alone while a file in it was changed this many seconds ago.
_QUIET_S = 1.0
# The same for a worktree that did not come to rest before: every attempt leaves copies behind.
_QUIET_AGAIN_S = 60.0
# What git writes into the reflog when HEAD moves to a commit that has a name already.
_MOVES_TO_NAMED_COMMITS = ("clone:", "checkout:", "reset:")
_COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Backup and editor leftovers never enter a salvage commit (#6539).
_NEVER_COMMITTED = (".bak", ".orig", "~")
SALVAGE_EXCLUDE_PATHSPECS: tuple[str, ...] = tuple(f":(exclude)*{ending}" for ending in _NEVER_COMMITTED)
# The exclude file that core/git/worktree.py writes into the git directory of a worktree.
LOCAL_EXCLUDES_FILENAME = "bernstein-local-excludes"
#: Empty file in the git directory of a worktree that Bernstein made. Git never copies it.
WORKTREE_MARK_FILENAME = "bernstein-worktree"
# Runner state. The logs in it are kept separately, and the keys must not be copied around.
_OWN_STATE_DIRS = tuple(
    f".sdd/{name}/" for name in ("runtime", "logs", "auth", "attestations", "metrics", "traces", "worktrees")
)

# Adapters, Claude Code and we ourselves write here. All of it is saved, but no task has it as its result.
_NO_PART_OF_A_RESULT = (".sdd/", ".claude/scheduled_tasks.json", ".claude/settings.local.json")

# What :func:`_report_once` has said already.
_reported: set[str] = set()
# Worktrees that :func:`remove_worktree` gave up on because their files kept changing.
_restless: set[Path] = set()


@dataclass(frozen=True)
class SalvageResult:
    """Outcome of a salvage attempt.

    Attributes:
        salvaged: True if dirty state was present and the filesystem copy
            holds all of it.
        had_changes: True if the worktree had uncommitted or untracked
            changes at the time of salvage.  ``salvaged`` implies
            ``had_changes`` but not vice-versa (dirty state could fail to
            be captured anywhere).
        branch: Name of the salvage branch created (if any).
        branch_pushed: True if the salvage branch was successfully pushed
            to the remote.
        patch_path: Directory with the filesystem copy. ``None`` when there
            was nothing to save or the copy was not complete.
        untracked_files: List of untracked file paths that were captured
            (purely informational).
        errors: Any non-fatal errors that occurred during salvage.
        changed_files: The paths that git showed as changed, untracked ones
            included.
        committed: True if the last commit on *branch* has the changed files.
        repositories: New repositories inside the worktree. They are not among
            *changed_files*.
    """

    salvaged: bool
    had_changes: bool
    branch: str | None = None
    branch_pushed: bool = False
    patch_path: Path | None = None
    untracked_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    committed: bool = False
    repositories: list[str] = field(default_factory=list)

    @property
    def leave_out(self) -> list[str]:
        """Pathspecs that keep *repositories* out of ``git add``, which would record a link nobody can follow."""
        return [f":(exclude,literal){name.removesuffix('/')}" for name in self.repositories]

    @property
    def leaves_changes(self) -> bool:
        """Whether git still sees changes in the worktree, so that only ``--force`` removes it."""
        return any(not self.committed or name.endswith(_NEVER_COMMITTED) for name in self.changed_files)


@dataclass(frozen=True)
class Removal:
    """Outcome of :func:`remove_worktree`.

    Attributes:
        removed: False when the directory has to stay, or when deleting it failed.
        saved: What was salvaged from it, also when it stays in the end.
            ``None`` when nothing could be.
    """

    removed: bool
    saved: SalvageResult | None = None


def _raise(exc: OSError) -> None:
    raise exc


def _collect_status(worktree_path: Path, *, env: Mapping[str, str] | None = None) -> tuple[list[str], list[str]] | None:
    """Return ``(changed, untracked)`` paths of the worktree, or ``None`` when git could not answer.

    *changed* includes *untracked*. ``.gitignore`` matches are in neither. A
    repository inside the worktree is one entry that ends with a slash.
    """
    records, stderr = run_git_z(
        # Configuration can make git silent about submodules.
        ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=none"],
        worktree_path,
        timeout=_SALVAGE_TIMEOUT_S,
        env=env,
    )
    if records is None:
        logger.warning("git status failed in %s: %s", worktree_path, stderr)
        return None
    return [record[3:] for record in records], [record[3:] for record in records if record.startswith("?? ")]


def files_hidden_by_us(checkout: Path) -> list[str] | None:
    """Return new files that git does not mention only because of our own exclude list.

    What we wrote ourselves is left out, as long as nobody changed it.

    Returns:
        Paths relative to *checkout*, or ``None`` when git could not answer.
    """
    # The setting, not the git directory: ``git worktree add`` copies the settings of the worktree
    # it runs in, so a worktree that someone makes in one of ours uses the list of that one.
    answer, stderr = run_git_z(
        ["config", "--path", "--default", "", "--get", "core.excludesFile"], checkout, timeout=10
    )
    if answer is None:
        logger.warning("Could not find the exclude list of %s: %s", checkout, stderr)
        return None
    ours = answer[0].removesuffix("\n") if answer else ""
    if os.path.basename(ours) != LOCAL_EXCLUDES_FILENAME or not os.path.isfile(ours):
        return []
    matched, stderr = run_git_z(
        ["ls-files", "--others", "--ignored", f"--exclude-from={ours}", "-z"], checkout, timeout=_SALVAGE_TIMEOUT_S
    )
    # A directory is a repository inside the worktree, see :func:`_repository_with_unsaved_work`.
    names = [
        name
        for name in matched or ()
        if not name.endswith("/")
        and not name.startswith(_OWN_STATE_DIRS)
        and not is_own_file(checkout, checkout / name)
        and not (name == "CLAUDE.md" and claude_md_origin(checkout / name) == "generated")
    ]
    if matched is not None and not names:
        return []
    # Our list took the place of the one the person has, if any.
    configured, _ = run_git_z(["config", "--path", "--get", "core.excludesFile"], _common_dir(checkout), timeout=10)
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    theirs = configured[0].removesuffix("\n") if configured else str(Path(config_home) / "git" / "ignore")
    visible, visible_stderr = run_git_z(
        ["-c", f"core.excludesFile={theirs}", "ls-files", "--others", "--exclude-standard", "-z"],
        checkout,
        timeout=_SALVAGE_TIMEOUT_S,
    )
    if matched is None or visible is None:
        logger.warning("Could not list the new files of %s: %s", checkout, stderr or visible_stderr)
        return None
    return sorted(set(names).intersection(visible))


def _common_dir(checkout: Path) -> Path:
    """Return the git directory that all worktrees share. Settings of one worktree do not apply there."""
    answer, stderr = run_git_z(["rev-parse", "--path-format=absolute", "--git-common-dir"], checkout, timeout=10)
    if not answer:
        raise OSError(f"git could not find the repository of {checkout}: {stderr}")
    return Path(answer[0].removesuffix("\n"))


def _git_dir(checkout: Path) -> Path:
    """Return the git directory of *checkout* alone, which goes when a linked worktree is removed."""
    answer, stderr = run_git_z(["rev-parse", "--absolute-git-dir"], checkout, timeout=10)
    if not answer:
        raise OSError(f"git could not find the repository of {checkout}: {stderr}")
    return Path(answer[0].removesuffix("\n"))


def mark_as_ours(worktree: Path) -> None:
    """Note in the git directory of *worktree* that Bernstein made it, so that a cleanup may remove it."""
    try:
        link = os.fsdecode((worktree / ".git").read_bytes()).removeprefix("gitdir:").strip()
        (worktree / link / WORKTREE_MARK_FILENAME).touch()
    except OSError as exc:
        logger.warning("Could not mark %s as made by Bernstein, a cleanup may leave it: %s", worktree, exc)


def made_by_us(worktree: Path, session_id: str) -> bool:
    """Return True when Bernstein made the worktree at *worktree*; False for one of a person, or when git cannot tell.

    The branch alone does not tell: an agent can switch to another one. The exclude list and the
    branch of this very session stand in for the mark in worktrees that an earlier version made.
    When it started on that branch, another branch of an agent will do. On any other, a person
    may have taken it over.
    """
    try:
        git_dir = _git_dir(worktree)
    except OSError:
        return False
    if any((git_dir / name).is_file() for name in (WORKTREE_MARK_FILENAME, LOCAL_EXCLUDES_FILENAME)):
        return True
    branch, _ = run_git_z(["rev-parse", "--abbrev-ref", "HEAD"], worktree, timeout=10)
    prefixes = (_AGENT_BRANCH_PREFIX, _SALVAGE_BRANCH_PREFIX)
    names = {f"{prefix}{session_id}" for prefix in prefixes}
    if not branch or not branch[0].startswith(prefixes):
        return False
    return branch[0].removesuffix("\n") in names or _first_branch(worktree) in names


def _first_branch(worktree: Path) -> str | None:
    """Return the branch that *worktree* was on before its first switch or rename, as far as git still knows."""
    moves, _ = run_git_z(["log", "-g", "-z", "--no-show-signature", "--format=%gs", "HEAD"], worktree, timeout=10)
    for move in reversed(moves or ()):
        if found := re.match(r"(?:checkout: moving from |Branch: renamed refs/heads/)(\S+) to ", move):
            return found[1]
    return None


def is_our_checkout(path: Path, session_id: str) -> bool:
    """Return True only when git confirms that *path* is a checkout, and one that Bernstein made.

    In a directory without a working ``.git`` git answers for the checkout around it, or not at all.
    """
    return _is_own_checkout(path) and made_by_us(path, session_id)


def _top_level(path: Path) -> Path | None:
    """Return the top directory of the checkout that git finds from *path*."""
    top, _ = run_git_z(["rev-parse", "--path-format=absolute", "--show-toplevel"], path, timeout=10)
    return Path(top[0].removesuffix("\n")).resolve() if top else None


def same_directory(one: Path, other: Path) -> bool:
    """Return True when both paths lead to the same directory, however they are spelled.

    macOS stores a letter with an accent as one character or as two, and finds the
    directory under both names. Git there prints the first form, apps write the second.
    A path that leads nowhere, such as a link to itself, is no directory at all.
    """
    if one == other:
        return True
    try:
        return one.resolve() == other.resolve() or _is_same_file(one, other)
    except (OSError, RuntimeError):  # Python 3.12 raises RuntimeError for a loop of links.
        return False


def _is_same_file(one: Path, other: Path) -> bool:
    try:
        return one.samefile(other)
    except (OSError, ValueError):
        return False


def prune_worktrees(repo_root: Path) -> None:
    """Let git forget the worktrees whose directory is gone, but none that may only be out of reach.

    Git takes a worktree it cannot look at for a deleted one. It then drops the index and
    HEAD, and with them what is only staged and commits that no branch has.
    """
    registered = _registered_places(repo_root)
    if registered is None:
        return
    base = repo_root / ".sdd" / "worktrees"
    ours = [repo_root.resolve(), *([base.resolve()] if _can_enter(base) else [])]
    unsure = [place for place in registered if _may_be_out_of_reach(place, ours)]
    commands = [["worktree", "prune"]]
    if unsure:
        _report_once(f"Git keeps its record of worktrees that may only be out of reach: {', '.join(map(str, unsure))}")
        # Without --force: should the directory be back by now, git looks for changes in it.
        gone = [place for place in registered if place not in unsure and not os.path.lexists(place)]
        commands = [["worktree", "remove", str(place)] for place in gone]
    for command in commands:
        try:
            run_git(command, repo_root, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("git %s failed in %s: %s", " ".join(command), repo_root, exc)


def _may_be_out_of_reach(place: Path, ours: Iterable[Path]) -> bool:
    """Return True unless *place* can be entered, or is certainly gone.

    Outside of *ours* a directory that is not there can be on a disk that is not mounted.
    """
    nearest = next((part for part in (place, *place.parents) if os.path.lexists(part)), None)
    if nearest is None or not _can_enter(nearest):
        return True
    return nearest != place and not any(place.is_relative_to(directory) for directory in ours)


def _can_enter(directory: Path) -> bool:
    try:
        os.stat(os.path.join(directory, "."))
    except OSError:
        return False
    return True


def is_registered(path: Path, registered: Collection[Path]) -> bool:
    """Return True when *path* is one of the worktrees that :func:`registered_worktrees` returned."""
    return path.resolve() in registered or any(_is_same_file(path, place) for place in registered)


def _is_own_checkout(path: Path) -> bool:
    """Return True when git run in *path* answers for *path* and not for a checkout around it."""
    top = _top_level(path)
    return top is not None and same_directory(top, path)


def _is_worktree_of(repo_root: Path, path: Path) -> bool:
    """Return True when *path* is a checkout that shares the history of *repo_root*.

    A registration alone does not show that: it outlives the directory, and
    someone can have set up a repository of their own in the same place.
    """
    common = [
        run_git_z(["rev-parse", "--path-format=absolute", "--git-common-dir"], place, timeout=10)[0]
        for place in (repo_root, path)
    ]
    if not common[0] or not common[1]:
        return False
    ours, theirs = (Path(answer[0].removesuffix("\n")) for answer in common if answer)
    return same_directory(ours, theirs) and _is_own_checkout(path)


def _repository_with_unsaved_work(checkout: Path) -> str | None:
    """Return the first repository inside *checkout* that may hold something no other place has.

    Tools clone their dependencies there, and those may go. People and agents
    also put repositories and worktrees there. Git does not mention one in an
    ignored directory or among files that the project tracks, so this looks into
    every directory. Raises when one cannot be read.

    After a container had the checkout, the settings of any repository in it can
    name programs, so git does not run there and every one of them counts.
    """
    contained = contained_worktree(checkout) is not None
    for root, dirs, files in os.walk(checkout, onerror=_raise):
        place = Path(root)
        bare = "HEAD" in files and "objects" in dirs and "refs" in dirs
        if contained and place != checkout and (bare or ".git" in dirs or ".git" in files):
            return place.relative_to(checkout).as_posix()
        if place != checkout and bare:
            if _bare_repository_with_commits(place, checkout):
                return place.relative_to(checkout).as_posix()
            dirs.remove("objects")
        if ".git" not in dirs and ".git" not in files:
            continue
        if place != checkout and _may_hold_unsaved_work(place, checkout):
            return place.relative_to(checkout).as_posix()
        module = _submodule_not_set_up(place) or _submodule_history_with_commits(place)
        if module is not None:
            return (place / module).relative_to(checkout).as_posix()
        if ".git" in dirs:
            dirs.remove(".git")
    return None


def _bare_repository_with_commits(repository: Path, checkout: Path) -> bool:
    """Return True when the bare *repository* in *checkout* may have commits of its own.

    A project can also track a bare repository, as a fixture for its tests. Git
    shows a change to that one like a change to any other file, but an ignore rule
    can hide the new files of a push.
    """
    tracked, untracked = (
        run_git_z(
            ["--literal-pathspecs", "ls-files", *others, "-z", "--", name],
            repository.parent,
            timeout=_SALVAGE_TIMEOUT_S,
        )[0]
        for others, name in (((), f"{repository.name}/HEAD"), (("--others",), repository.name))
    )
    if tracked is None or untracked is None:
        raise OSError(f"git could not tell whether {repository} is tracked")
    if tracked and not untracked:
        return False
    options = (f"--git-dir={repository}", f"--work-tree={checkout}")
    cloned = _commits_of_the_clone(repository, checkout)
    return _has_commits_of_its_own(checkout, "HEAD", "--all", inside=checkout, options=options, known=cloned)


def _commits_of_the_clone(repository: Path, checkout: Path) -> list[str]:
    """Return the commits that a bare *repository* got from a remote that stays, when it was cloned.

    A bare clone has no remote-tracking branches. Its branches look the same as
    those that someone pushed to it. But a clone writes all of them to
    ``packed-refs`` and then writes ``HEAD``. A push writes a file for each, and
    whatever packs those later leaves a ``packed-refs`` that is newer. A fetch
    can write ``HEAD`` again. After one, only ``FETCH_HEAD`` counts.
    """
    remotes, _ = run_git_z([f"--git-dir={repository}", "remote", "-v"], checkout, timeout=_SALVAGE_TIMEOUT_S)
    sources = [
        line.partition("\t")[2].removesuffix(" (fetch)")
        for line in "".join(remotes or []).split("\n")
        if line.endswith(" (fetch)")
    ]
    if not sources or not all(_exists_outside(source, repository, checkout) for source in sources):
        return []
    packed = repository / "packed-refs"
    if (repository / "FETCH_HEAD").exists() or not packed.exists():
        return []
    if packed.stat().st_mtime_ns > (repository / "HEAD").stat().st_mtime_ns:
        return []
    return [line.partition(" ")[0] for line in packed.read_text("utf-8", "surrogateescape").splitlines()]


def _submodule_not_set_up(checkout: Path) -> str | None:
    """Return a submodule without a repository in which someone put files. Git does not mention those."""
    entries, stderr = run_git_z(["ls-files", "--stage", "-z"], checkout, timeout=_SALVAGE_TIMEOUT_S)
    if entries is None:
        raise OSError(f"git could not list the submodules of {checkout}: {stderr}")
    for name in (entry.split("\t", 1)[1] for entry in entries if entry.startswith("160000 ")):
        module = checkout / name
        if os.path.lexists(module / ".git") or not os.path.lexists(module):
            continue
        if not module.is_dir() or any(module.iterdir()):
            return name
    return None


def _submodule_history_with_commits(checkout: Path) -> str | None:
    """Return a submodule whose history goes together with *checkout* and may have commits of its own.

    Git keeps that history in the git directory of the worktree, also after the
    project has removed the submodule.
    """
    modules = _git_dir(checkout) / "modules"
    if not modules.is_dir():
        return None
    for root, dirs, files in os.walk(modules, onerror=_raise):
        if "HEAD" not in files or "objects" not in dirs:
            continue
        dirs[:] = [name for name in dirs if name == "modules"]
        # Its settings name a directory that can be gone, and then git does not start without another one.
        options = (f"--git-dir={root}", f"--work-tree={checkout}")
        if _has_commits_of_its_own(checkout, "HEAD", "--all", inside=checkout, options=options):
            return Path(root).relative_to(modules).as_posix()
    return None


def _may_hold_unsaved_work(repository: Path, checkout: Path) -> bool:
    """Return True unless *repository* can go together with the *checkout* it is in."""
    if (
        not _is_own_checkout(repository)
        or hidden_edits(repository) != []
        or _collect_status(repository) != ([], [])
        or files_hidden_by_us(repository) != []
        or _has_autostash(repository)
    ):
        return True
    history = _common_dir(repository)
    if _goes_with(history, checkout):
        return _has_commits_of_its_own(repository, "HEAD", "--all", inside=checkout)
    # A worktree of a repository that stays, such as the project itself. Its branches stay as well.
    return _unfinished(repository) is not None


def _has_commits_of_its_own(
    repository: Path, *revisions: str, inside: Path, options: tuple[str, ...] = (), known: Iterable[str] = ()
) -> bool:
    """Return True when *revisions* may lead to a commit that exists only in the checkout *inside*.

    A commit on a branch of a remote exists there too, unless the remote is a
    clone that goes as well or is gone already. After a shallow fetch, or one by
    commit ID, no branch names the commit that is checked out, but git notes
    what it fetched. A clone can also have tags that are on no branch of its
    remote. Nothing tells those from a tag that someone made here, so they count
    only when every commit made or merged here is known from elsewhere. The
    caller can name more commits that are *known* to exist elsewhere.
    """

    def _ask(*command: str) -> list[str] | None:
        return run_git_z([*options, *command], repository, timeout=_SALVAGE_TIMEOUT_S)[0]

    def _unknown_to(places: Iterable[str], commits: Iterable[str], fetched: Iterable[str] = ()) -> bool:
        # What git noted at a fetch can be gone since. When one of *commits* is, git fails, as it should:
        # nobody can tell then what is below it.
        return _ask("rev-list", "-1", *commits, "--not", *places, "--ignore-missing", *fetched) != []

    def _lines_of(name: str) -> list[str]:
        place = _ask("rev-parse", "--path-format=absolute", "--git-path", name)
        if not place:
            raise OSError(f"git could not find {name} of {repository}")
        try:
            return Path(os.fsdecode(place[0].removesuffix("\n"))).read_text("utf-8", "surrogateescape").splitlines()
        except FileNotFoundError:
            return []

    if _ask("rev-parse", "--verify", "--quiet", "HEAD") is None:
        if _lines_of("logs/HEAD"):
            return True  # Someone was on a commit here before.
        # Nothing was ever checked out: a new repository, or one that only fetched.
        revisions = tuple(revision for revision in revisions if revision != "HEAD")
    remotes = _ask("remote", "-v")
    if remotes is None:
        return True
    going: list[str] = []
    for line in "".join(remotes).split("\n"):
        name, _, address = line.partition("\t")
        source, is_fetch, _ = address.rpartition(" (fetch)")
        if is_fetch and not _exists_outside(source, repository, inside) and not _is_bare(source, repository):
            going.append(name)
    elsewhere = [*(f"--exclude={name}/*" for name in going), "--remotes"]
    if not _unknown_to(elsewhere, revisions):
        return False
    only_from_outside = not going
    fetched = [*known]
    for line in _lines_of("FETCH_HEAD"):
        commit, _, note = line.partition("\t")
        if _exists_outside(note.partition("\t")[2], repository, inside):
            fetched.append(commit)
        else:
            only_from_outside = False
    if only_from_outside:
        # Git does not note where the commits of a shallow history came from.
        fetched += _lines_of("shallow")
    fetched = [commit for commit in fetched if _COMMIT_ID.fullmatch(commit)]
    if not _unknown_to(elsewhere, revisions, fetched):
        return False
    moves = _ask("log", "--walk-reflogs", "-z", "--format=%H %gs", "HEAD")
    if not moves or not only_from_outside:
        return True
    # A fast-forward is among these: the commit can be from a worktree or another clone in *inside*.
    made_here = {
        commit
        for commit, _, reason in (move.partition(" ") for move in moves)
        if not reason.startswith(_MOVES_TO_NAMED_COMMITS)
    }
    if made_here and _unknown_to(elsewhere, sorted(made_here), fetched):
        return True
    return _unknown_to([*elsewhere, "--tags"], revisions, fetched)


def _local_paths(source: str, repository: Path) -> list[Path]:
    """Return where git finds *source* on this computer. Nothing when it is on another one."""
    head, colon, _ = source.partition(":")
    # A single letter is a drive on Windows.
    if colon and len(head) > 1 and "/" not in head and head != "file":
        return []
    path = source
    if head == "file":
        with contextlib.suppress(ValueError):  # A malformed address leads nowhere, and neither does this path.
            path = url2pathname(urlsplit(source).path)
    if "\0" in path:
        path = source
    place = repository / path
    # Git leaves out the ending. The root directory has no name to add it to.
    return [place, place.with_name(f"{place.name}.git")] if place.name else [place]


def _exists_outside(note: str, repository: Path, checkout: Path) -> bool:
    """Return True when a source of commits does not go together with *checkout*.

    Args:
        note: The address of a remote, or what ``FETCH_HEAD`` says about a source.
        repository: Where git fetched. A relative path starts there.
        checkout: The directory that is about to go.
    """
    places = _local_paths(note.split("' of ", 1)[-1], repository)
    return not places or any(_stays_without(checkout, place) for place in places)


def _is_bare(source: str, repository: Path) -> bool:
    """Return True when *source* is a bare repository, such as the cache a build tool clones from."""
    return any(
        run_git_z(["rev-parse", "--is-bare-repository"], place, timeout=10)[0] == ["true\n"]
        for place in _local_paths(source, repository)
    )


def _stays_without(checkout: Path, source: Path) -> bool:
    """Return True when *source* is there and keeps its commits when *checkout* goes.

    A linked worktree, or a clone made with ``--shared``, has them in another
    repository.
    """
    if not source.exists() or _goes_with(source, checkout):
        return False
    if source.is_file() and source.name != ".git":
        return True  # A bundle.
    objects, _ = run_git_z(["rev-parse", "--path-format=absolute", "--git-path", "objects"], source, timeout=10)
    if not objects:
        return False
    pending, seen = [Path(objects[0].removesuffix("\n"))], set[Path]()
    while pending:
        store = pending.pop().resolve()
        if store in seen:
            continue
        seen.add(store)
        if _goes_with(store, checkout):
            return False
        others = store / "info" / "alternates"
        if others.is_file():
            lines = others.read_text("utf-8", "surrogateescape").splitlines()
            pending.extend(store / line for line in lines if line and not line.startswith("#"))
    return True


def _goes_with(place: Path, checkout: Path) -> bool:
    """Return True when *place* is removed together with the worktree *checkout*."""
    return _is_inside(place, checkout) or _is_inside(place, _git_dir(checkout))


def _has_autostash(checkout: Path) -> bool:
    """Return True when git has put edits aside until a merge or rebase ends.

    They are then in no file, and ``git status`` does not mention them.
    """
    names = ("MERGE_AUTOSTASH", "rebase-merge/autostash", "rebase-apply/autostash")
    answer, stderr = run_git_z(
        ["rev-parse", "--path-format=absolute", *(part for name in names for part in ("--git-path", name))],
        checkout,
        timeout=10,
    )
    if not answer:
        raise OSError(f"git could not find the state of {checkout}: {stderr}")
    return any(os.path.lexists(place) for place in answer[0].splitlines())


def _salvage_dir(repo_root: Path, session_id: str, ts: int) -> Path:
    """Create a new ``.sdd/runtime/salvage/<session-id>-<timestamp>/`` directory."""
    base = repo_root / _SALVAGE_DIR_REL
    base.mkdir(parents=True, exist_ok=True)
    for attempt in itertools.count(1):
        out = base / (f"{session_id}-{ts}" if attempt == 1 else f"{session_id}-{ts}-{attempt}")
        try:
            out.mkdir(mode=0o700)  # The copies can be of files that only their owner may read.
        except FileExistsError:
            continue  # An earlier salvage in the same second.
        return out
    raise AssertionError("unreachable")


def _entry_for(checkout: Path, name: str) -> dict[str, str]:
    """Return what a listing in the filesystem copy says about the file *name*."""
    source = checkout / name
    if source.is_symlink():
        return {"path": name, "link_target": os.readlink(source)}
    return {"path": name, "base64": base64.b64encode(source.read_bytes()).decode("ascii")}


def _not_copied_yet(repo_root: Path, checkout: Path, session_id: str, names: list[str]) -> list[str]:
    """Return which of *names* no earlier copy for the session has with the same content.

    A salvage commit does not take files that we hide, so they are still there
    when the next sweep looks at a worktree that could not be removed.
    """
    if not names:
        return []
    saved: set[tuple[object, ...]] = set()
    for copy in _copies_of(repo_root, session_id):
        for listing in ("untracked.json", "modified.json"):
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
                entries = json.loads((copy / listing).read_text(encoding="utf-8"))["files"]
                saved.update(tuple(sorted(entry.items())) for entry in entries)
    return [name for name in names if tuple(sorted(_entry_for(checkout, name).items())) not in saved]


def _copies_of(repo_root: Path, session_id: str) -> Iterator[Path]:
    """Yield the directories with filesystem copies for the session."""
    return (repo_root / _SALVAGE_DIR_REL).glob(f"{glob.escape(session_id)}-*")


def _index_is_copied(repo_root: Path, checkout: Path, session_id: str, env: Mapping[str, str]) -> bool:
    """Return True when no version of a file is only in the index of *checkout*.

    That is so while each staged version equals the file on the disk. Otherwise
    an earlier copy for the session has to have the same staged versions.
    """
    diff = ["diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all"]
    unstaged, _ = run_git_z([*diff, "--name-only", "-z"], checkout, timeout=_SALVAGE_TIMEOUT_S, env=env)
    staged, _ = run_git_z(
        [*diff, "--name-only", "-z", "--cached", "HEAD"], checkout, timeout=_SALVAGE_TIMEOUT_S, env=env
    )
    if unstaged is None or staged is None:
        return False
    if not set(unstaged).intersection(staged):
        return True
    conflicts = _conflicting_versions(checkout, env)
    with tempfile.TemporaryDirectory(prefix="bernstein-index-") as tmp:
        now = Path(tmp) / "staged.patch"
        if not _write_diff(checkout, now, ["--cached", "HEAD"], env).ok:
            return False
        for copy in _copies_of(repo_root, session_id):
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                listing = copy / "conflicts.json"
                known = json.loads(listing.read_text(encoding="utf-8"))["files"] if listing.exists() else []
                if known == conflicts and filecmp.cmp(now, copy / "staged.patch", shallow=False):
                    return True
    return False


def _write_diff(checkout: Path, target: Path, scope: list[str], env: Mapping[str, str] | None) -> GitResult:
    return run_git(
        ["diff", "--binary", "--no-ext-diff", "--no-textconv", f"--output={target}", *scope],
        checkout,
        timeout=_SALVAGE_TIMEOUT_S,
        env=env,
    )


def _has_bytes(place: Path) -> bool:
    """Return True when a copy can hold *place*: not when it is gone, or a directory or a pipe is there."""
    return place.is_symlink() or place.is_file()


def _write_patch_fallback(
    worktree_path: Path,
    repo_root: Path,
    session_id: str,
    changed_files: list[str],
    untracked_files: list[str],
    ts: int,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Path | None, list[str]]:
    """Dump the worktree's dirty state to a filesystem salvage directory.

    Must run *before* the branch path, which commits the work and leaves
    ``git diff HEAD`` empty. Writes to ``.sdd/runtime/salvage/<id>-<ts>/``:

    - ``diff.patch``: ``git diff --binary HEAD``, written by git itself so that
      no byte is lost in decoding.
    - ``staged.patch``: ``git diff --binary --cached HEAD``. A file can be
      staged in one version and edited further, and both exist only here.
    - ``untracked.json``: untracked paths with their bytes in base64, or the
      target when the path is a symbolic link.
    - ``modified.json``: the same for changed tracked files. A diff has the
      content after git normalized its line endings or ran a clean filter.
    - ``conflicts.json``: the versions of files with an unresolved merge
      conflict, when there are any. No diff has them.

    Args:
        worktree_path: Path to the dirty worktree.
        repo_root: Repository root used to resolve the salvage directory.
        session_id: Agent session identifier.
        changed_files: Changed paths from :func:`_collect_status`.
        untracked_files: Untracked paths from :func:`_collect_status`.
        ts: Unix timestamp used in the salvage directory name.
        env: Environment that makes git show hidden edits too.

    Returns:
        Tuple of (salvage directory path, errors). With any error the path is
        ``None``: an incomplete copy is removed, so that repeated sweeps do not
        pile them up.
    """
    out_dir = _salvage_dir(repo_root, session_id, ts)
    try:
        errors = _fill_salvage_dir(out_dir, worktree_path, session_id, changed_files, untracked_files, ts, env)
    except Exception as exc:
        errors = [f"patch fallback: {exc}"]
    if errors:
        shutil.rmtree(out_dir, ignore_errors=True)  # Created above and holds only copies.
        return None, errors
    return out_dir, []


def _fill_salvage_dir(
    out_dir: Path,
    worktree_path: Path,
    session_id: str,
    changed_files: list[str],
    untracked_files: list[str],
    ts: int,
    env: Mapping[str, str] | None,
) -> list[str]:
    """Write the files that :func:`_write_patch_fallback` describes and return what went wrong."""
    errors: list[str] = []
    for name, scope in (("diff.patch", ["HEAD"]), ("staged.patch", ["--cached", "HEAD"])):
        diff_r = _write_diff(worktree_path, out_dir / name, scope, env)
        if not diff_r.ok:
            errors.append(f"git diff {' '.join(scope)}: {diff_r.stderr.strip()}")

    known_untracked = set(untracked_files)
    modified = [name for name in changed_files if name not in known_untracked and _has_bytes(worktree_path / name)]
    for listing, names in (("untracked.json", untracked_files), ("modified.json", modified)):
        payload: list[dict[str, str]] = []
        for rel in names:
            try:
                payload.append(_entry_for(worktree_path, rel))
            except OSError as exc:
                errors.append(f"read {rel!r}: {exc}")
        (out_dir / listing).write_text(
            json.dumps({"session_id": session_id, "files": payload}, indent=2), encoding="utf-8"
        )

    conflicts = _conflicting_versions(worktree_path, env)
    if conflicts:
        (out_dir / "conflicts.json").write_text(
            json.dumps({"session_id": session_id, "files": conflicts}, indent=2), encoding="utf-8"
        )

    # Human-readable marker so operators can spot the salvage at a glance.
    (out_dir / "README.txt").write_text(
        "Salvaged uncommitted worktree state.\n"
        f"session_id: {session_id}\n"
        f"timestamp: {ts}\n"
        f"untracked_count: {len(untracked_files)}\n"
        "\n"
        "Restore with:\n"
        "  git apply diff.patch\n"
        "staged.patch is what was staged; apply it instead to get that version of the files.\n"
        "untracked.json lists the other files: base64 is the content, link_target is where a link points.\n"
        "modified.json has the changed files in the same form, with the exact bytes that a patch can normalize.\n"
        + (
            "conflicts.json has the versions of files with an unresolved merge conflict:\n"
            "stage 1 is the common ancestor, 2 is ours, 3 is theirs. staged.patch leaves these files out.\n"
            if conflicts
            else ""
        ),
        encoding="utf-8",
    )
    return errors


def _conflicting_versions(checkout: Path, env: Mapping[str, str] | None) -> list[dict[str, str]]:
    """Return every version that the index holds of files with an unresolved conflict.

    Raises when one cannot be read: the index goes with the worktree, and after
    that git deletes them.
    """
    entries, stderr = run_git_z(["ls-files", "--unmerged", "-z"], checkout, timeout=_SALVAGE_TIMEOUT_S, env=env)
    if entries is None:
        raise OSError(f"git could not list the merge conflicts: {stderr}")
    versions: list[dict[str, str]] = []
    for entry in entries:
        description, path = entry.split("\t", 1)
        mode, blob, stage = description.split(" ")
        git_args, git_env = agent_git(["cat-file", "blob", blob], checkout)
        content = subprocess.run(
            ["git", *git_args], cwd=checkout, capture_output=True, timeout=_SALVAGE_TIMEOUT_S, check=True, **git_env
        ).stdout
        versions.append(
            {"path": path, "stage": stage, "mode": mode, "base64": base64.b64encode(content).decode("ascii")}
        )
    return versions


def _is_branch_of(session_id: str, branch: str) -> bool:
    """Return True when salvage may commit on *branch*: that of an agent, or the one salvage made of it."""
    return branch.startswith(_AGENT_BRANCH_PREFIX) or branch == f"{_SALVAGE_BRANCH_PREFIX}{session_id}"


def _changes_protected_files(repo_root: Path, branch: str) -> bool:
    """Return whether *branch* changes a protected file, or Git cannot tell."""
    from bernstein.core.git.protected_changes import ChangeUnreadableError, changed_files
    from bernstein.core.security.protected_paths import protected_paths

    try:
        return bool(protected_paths(changed_files(repo_root, branch)))
    except ChangeUnreadableError:
        return True


def _try_salvage_branch(
    worktree_path: Path,
    repo_root: Path,
    session_id: str,
    *,
    push: bool,
    leave_out: Iterable[str] = (),
) -> tuple[str | None, bool, list[str]]:
    """Attempt to capture dirty state as a ``salvage/<id>`` branch.

    Strategy:
    1. ``git add -A`` inside the worktree so tracked edits + new files land
       on the index.  ``.gitignore`` matches are skipped by ``git add``;
       backup and editor files (``SALVAGE_EXCLUDE_PATHSPECS``) are excluded
       by pathspec.
    2. ``git commit -m "WIP: salvage <id>"`` (allowed-empty so we still
       leave an audit marker when the diff is trivial).
    3. Rename the current branch ref to ``salvage/<id>`` via
       ``git branch -M`` so the worktree's agent branch becomes the
       salvage branch (the worktree is about to be removed anyway). An
       earlier salvage under that name first gets a name of its own.
    4. If enabled, push ``salvage/<id>`` to the remote (best-effort),
       unless the branch changes protected files.

    Args:
        worktree_path: Path to the dirty worktree.
        repo_root: Repository root. What the branch changes is measured
            against its ``HEAD``.
        session_id: Agent session identifier.
        push: Whether to push the local salvage branch to ``origin``.
        leave_out: See :attr:`SalvageResult.leave_out`.

    Returns:
        Tuple of (branch name, pushed, errors).  ``branch`` is ``None``
        if the branch could not be created for any reason.
    """
    errors: list[str] = []
    branch = f"{_SALVAGE_BRANCH_PREFIX}{session_id}"

    # 0. Only ever act on an agent branch. ``git`` resolves a cwd that is no
    #    longer a registered worktree by walking up to the enclosing repo, so a
    #    stale ``.sdd/worktrees/<id>`` directory makes every command below run
    #    against the OPERATOR checkout: ``add -A`` stages ``.sdd``, ``commit``
    #    lands on the integration branch and ``branch -M`` renames that branch
    #    to ``salvage/<id>`` - the branch is then gone. Measured 2026-09-02.
    #    The filesystem patch fallback still captures the work, so refusing here
    #    loses nothing.
    head_r = run_git(["rev-parse", "--abbrev-ref", "HEAD"], worktree_path, timeout=_SALVAGE_TIMEOUT_S)
    current_branch = head_r.stdout.strip() if head_r.ok else ""
    if not _is_branch_of(session_id, current_branch):
        logger.error(
            "salvage REFUSED: session=%s worktree=%s is on branch %r, not %s* - "
            "committing or renaming here would hit the operator's branch",
            session_id,
            worktree_path,
            current_branch,
            _AGENT_BRANCH_PREFIX,
        )
        errors.append(f"refusing salvage on non-agent branch {current_branch!r}")
        return None, False, errors

    # 1. Stage everything (including untracked files), skipping .gitignore matches
    #    and backup/editor leftovers.
    add_r = run_git(
        ["add", "-A", "--", ".", *SALVAGE_EXCLUDE_PATHSPECS, *leave_out], worktree_path, timeout=_SALVAGE_TIMEOUT_S
    )
    if not add_r.ok:
        logger.warning(
            "salvage step 1/4 FAILED (git add -A): session=%s worktree=%s stderr=%s",
            session_id,
            worktree_path,
            add_r.stderr.strip(),
        )
        errors.append(f"git add -A: {add_r.stderr.strip()}")
        return None, False, errors
    logger.info("salvage step 1/4 ok (git add -A): session=%s worktree=%s", session_id, worktree_path)

    # 2. Commit.  --allow-empty so we leave a breadcrumb even when the diff
    #    is purely whitespace or already staged-and-reverted.
    msg = f"WIP: salvage {session_id}"
    commit_r = run_git(
        [
            "-c",
            "user.email=bernstein@salvage.local",
            "-c",
            "user.name=bernstein-salvage",
            "commit",
            "--allow-empty",
            "-m",
            msg,
        ],
        worktree_path,
        timeout=_SALVAGE_TIMEOUT_S,
    )
    if not commit_r.ok:
        logger.warning(
            "salvage step 2/4 FAILED (git commit): session=%s worktree=%s stderr=%s",
            session_id,
            worktree_path,
            commit_r.stderr.strip(),
        )
        errors.append(f"git commit: {commit_r.stderr.strip()}")
        return None, False, errors
    logger.info("salvage step 2/4 ok (git commit %r): session=%s", msg, session_id)

    # 3. Rename current branch to salvage/<id>.
    problem = _keep_earlier_salvage(worktree_path, branch)
    if problem is not None:
        logger.warning("salvage step 3/4 FAILED (%s): session=%s worktree=%s", problem, session_id, worktree_path)
        errors.append(problem)
        return None, False, errors
    rename_r = run_git(["branch", "-M", branch], worktree_path, timeout=_SALVAGE_TIMEOUT_S)
    if not rename_r.ok:
        logger.warning(
            "salvage step 3/4 FAILED (git branch -M %s): session=%s worktree=%s stderr=%s",
            branch,
            session_id,
            worktree_path,
            rename_r.stderr.strip(),
        )
        errors.append(f"git branch -M {branch}: {rename_r.stderr.strip()}")
        return None, False, errors
    logger.info("salvage step 3/4 ok (branch renamed to %s): session=%s", branch, session_id)

    if not push:
        logger.info("salvage step 4/4 skipped (push disabled): session=%s", session_id)
        return branch, False, errors

    # 4. Push best-effort.
    pushed, push_errors = push_salvage_branch(repo_root, branch, session_id)
    return branch, pushed, [*errors, *push_errors]


def _keep_earlier_salvage(worktree_path: Path, branch: str) -> str | None:
    """Give the commits on an existing *branch* another name, unless ``HEAD`` has them. Return what went wrong."""
    name = f"refs/heads/{branch}"
    found = run_git(
        ["for-each-ref", "--format=%(objectname) %(refname)", name], worktree_path, timeout=_SALVAGE_TIMEOUT_S
    )
    if not found.ok:
        return f"git for-each-ref {name}: {found.stderr.strip()}"
    # The pattern also finds branches below that name.
    earlier = next((line.split()[0] for line in found.stdout.splitlines() if line.split()[1] == name), None)
    if earlier is None:
        return None
    if run_git(["merge-base", "--is-ancestor", earlier, "HEAD"], worktree_path, timeout=_SALVAGE_TIMEOUT_S).ok:
        return None
    kept = f"{branch}-earlier-{earlier}"
    # The name says which commit it is, so it can be there already only for the same one.
    result = run_git(["update-ref", f"refs/heads/{kept}", earlier], worktree_path, timeout=_SALVAGE_TIMEOUT_S)
    if not result.ok:
        return f"git update-ref {kept}: {result.stderr.strip()}"
    logger.warning("An earlier salvage was on %s. It is on %s now", branch, kept)
    return None


def push_salvage_branch(repo_root: Path, branch: str, session_id: str) -> tuple[bool, list[str]]:
    """Push *branch* to ``origin`` unless it changes protected files. Return ``(pushed, errors)``.

    This can take a minute, so a cleanup pushes after it has removed the
    worktree that was saved: work that someone saves there in the meantime
    would otherwise be lost.

    What the branch changes is measured against the ``HEAD`` of *repo_root*. In
    the worktree itself ``HEAD`` is the branch, so nothing would differ.
    """
    # A pushed workflow can run at once, and nobody approved this branch.
    if _changes_protected_files(repo_root, branch):
        logger.warning(
            "salvage step 4/4 skipped (%s changes protected files, so it stays on this machine): session=%s",
            branch,
            session_id,
        )
        return False, []
    try:
        push_r = run_git(["push", "--set-upstream", "origin", branch], repo_root, timeout=60)
        problem = None if push_r.ok else push_r.stderr.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        problem = str(exc)
    if problem is None:
        logger.info("salvage step 4/4 ok (pushed %s to origin): session=%s", branch, session_id)
        return True, []
    logger.warning(
        "salvage step 4/4 FAILED (git push origin %s): session=%s stderr=%s "
        "-- branch is committed locally but not pushed; filesystem patch fallback still applies",
        branch,
        session_id,
        problem,
    )
    return False, [f"git push origin {branch}: {problem}"]


def registered_worktrees(repo_root: Path) -> set[Path] | None:
    """Return the real paths git lists as worktrees of *repo_root*.

    ``None`` when git could not answer, which is not the same as "none".
    """
    places = _registered_places(repo_root)
    return None if places is None else {place.resolve() for place in places}


def _registered_places(repo_root: Path) -> list[Path] | None:
    """Return the paths of :func:`registered_worktrees` as git has them, also when a link in them leads nowhere now."""
    # A path may contain a newline, so ask for NUL-ended records.
    records, stderr = run_git_z(["worktree", "list", "--porcelain", "-z"], repo_root, timeout=10)
    if records is None:
        # Git before 2.36 has no ``-z`` here. A path with a newline then looks unregistered and stays.
        output, stderr = run_git_z(["worktree", "list", "--porcelain"], repo_root, timeout=10)
        records = output[0].split("\n") if output else None
    if records is None:
        logger.warning("git could not list the worktrees of %s: %s", repo_root, stderr)
        return None
    # Git prints real paths with forward slashes, whatever link leads to the checkout.
    return [Path(line.removeprefix("worktree ")) for line in records if line.startswith("worktree ")]


def worktree_directories(base: Path) -> list[Path]:
    """Return the directories in *base* that a sweep has to look at, sorted by name.

    Our lock directory is not among them. Never raises: when *base* is something
    else than a directory we can read, it is left alone and reported.
    """
    try:
        entries = sorted(base.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        _report_once(f"Leaving {base} alone: {exc}")
        return []
    return [entry for entry in entries if entry.name.lower() != ".locks" and os.path.isdir(entry)]


def _report_once(message: str) -> None:
    """Warn about *message*. Hygiene runs all the time, so once per process."""
    logger.log(logging.DEBUG if message in _reported else logging.WARNING, "%s", message)
    _reported.add(message)


def _is_only_runner_state(path: Path) -> bool:
    """Return True when *path* holds nothing but what runners leave behind.

    That is the ``.git`` pointer file of a former worktree and files under
    ``.sdd/runtime`` and ``.sdd/logs``. A link is something else: its target is
    somewhere we never created. So is anything that cannot be read.
    """
    try:
        for root, dirs, files in os.walk(path, onerror=_raise):
            here = Path(root)
            if any((here / name).is_symlink() for name in (*dirs, *files)):
                return False
            for name in files:
                parts = (here / name).relative_to(path).parts
                if parts == (".git",):
                    # Git writes one line. With anything more in it, someone else did.
                    if not (here / name).is_file() or not re.fullmatch(
                        rb"gitdir: [^\r\n]+\r?\n?", (here / name).read_bytes()
                    ):
                        return False
                elif len(parts) < 3 or parts[0] != ".sdd" or parts[1] not in {"runtime", "logs"}:
                    return False
    except OSError:
        return False
    return True


def prepare_removal(
    repo_root: Path, path: Path, session_id: str, *, agent_branch_only: bool = False, commit: bool = True
) -> SalvageResult | None:
    """Save what only *path* holds, and tell whether it may be removed.

    Never raises: when anything cannot be read or saved, the answer is no. A
    commit hook can run for a long time after the copy, so whoever deletes the
    directory has to look again. :func:`remove_worktree` does both.

    Args:
        repo_root: Repository root that receives the copies.
        path: Directory about to be removed.
        session_id: Agent session identifier.
        agent_branch_only: Leave changes on any other branch where they are,
            without a copy. For a sweep that also visits worktrees of people.
        commit: See :func:`salvage_worktree`.

    Returns:
        ``None`` when *path* has to stay; the log says why. Otherwise what was
        salvaged from it.
    """
    try:
        registered = registered_worktrees(repo_root)
        copies = (repo_root / _SALVAGE_DIR_REL, repo_root / _AGENT_LOGS_DIR_REL / session_id)
        if registered is None or path.is_symlink():
            reason = "it is a link" if registered is not None else "git could not list the worktrees"
        elif any(_is_inside(place, path) for place in copies):
            reason = "a link puts the copies of its work inside it"
        elif is_registered(path, registered) and _is_worktree_of(repo_root, path):
            if not made_by_us(path, session_id):
                _report_once(f"Keeping {path}: Bernstein did not make this worktree")
                return None
            preserve_runner_logs(repo_root, path, session_id)
            if agent_branch_only and not _is_clean_or_on_agent_branch(path, session_id):
                reason = "it has uncommitted changes and is not on an agent branch"
            else:
                saved = salvage_worktree(repo_root, path, session_id, push=False, commit=commit)
                if saved.salvaged or not saved.had_changes:
                    return saved
                reason = f"its uncommitted work is not saved anywhere else ({'; '.join(saved.errors)})"
        elif _is_only_runner_state(path):
            tracked = tracked_files(repo_root)
            if tracked is not None and not tracked.overlaps(path):
                preserve_runner_logs(repo_root, path, session_id)
                _set_aside_runner_state(repo_root, path, session_id)
                return SalvageResult(salvaged=False, had_changes=False)
            reason = (
                "the repository tracks files in it" if tracked is not None else "git could not list the tracked files"
            )
        else:
            # Git resolves a command in here to the checkout around it, so salvage cannot help.
            reason = (
                "git does not treat it as a worktree and it holds files that may exist nowhere else. "
                "Move out what you need, then delete the directory"
            )
    except Exception as exc:
        logger.warning("Could not save the work in %s", path, exc_info=True)
        reason = f"saving its work failed: {exc}"
    _report_once(f"Keeping {path}: {reason}")
    return None


def remove_worktree(
    repo_root: Path,
    path: Path,
    session_id: str,
    delete: Callable[[], bool],
    *,
    agent_branch_only: bool = False,
) -> Removal:
    """Save what only *path* holds and remove it, unless something cannot be saved.

    Every sweep under ``.sdd/worktrees`` goes through here, so that they agree
    on what is safe to delete. Someone can save a file in the worktree while we
    copy it or while a commit hook runs. So the last thing before the removal is
    another look, and anything new is saved as well. Nothing cleans the copies
    up, so there are none while files in the worktree are being changed.

    Args:
        repo_root: Repository root that receives the copies.
        path: Directory to remove.
        session_id: Agent session identifier.
        delete: Deletes *path* without asking, and tells whether it did.
        agent_branch_only: See :func:`prepare_removal`.
    """
    if _is_being_changed(path):
        _report_once(f"Keeping {path}: files in it are being changed")
        return Removal(removed=False, saved=None)
    saved: SalvageResult | None = None
    for attempt in range(1, _REMOVAL_ATTEMPTS + 1):
        latest = prepare_removal(
            repo_root,
            path,
            session_id,
            agent_branch_only=agent_branch_only,
            # A hook can write a file on every commit, so the last attempt goes without one.
            commit=attempt < _REMOVAL_ATTEMPTS,
        )
        if latest is None:
            return Removal(removed=False, saved=saved)
        saved = latest if saved is None else _both(saved, latest)
        # Ours comes first: git does not mention hidden files or what is in an ignored directory.
        if not _is_saved(repo_root, path, session_id):
            continue
        if not latest.leaves_changes and _git_removes(repo_root, path):
            return Removal(removed=True, saved=saved)
        # Git refuses because of a repository inside, or because of something that is new since our look.
        if latest.leaves_changes or _is_saved(repo_root, path, session_id):
            return Removal(removed=delete(), saved=saved)
    _restless.add(path)
    _report_once(f"Keeping {path}: files in it change while it is being saved")
    return Removal(removed=False, saved=saved)


def _is_being_changed(path: Path) -> bool:
    """Return True when a file with unsaved work in the worktree at *path* has just been changed, and again since.

    A worktree that did not come to rest before has to be quiet for longer, and
    then nobody waits for it. Never raises: :func:`prepare_removal` asks git
    again, and keeps the worktree when it gets no answer either.
    """
    try:
        if path.is_symlink() or not path.is_dir() or not _is_own_checkout(path):
            return False
        latest = _last_change(path)
        if latest is None:
            return False
        age = time.time() - latest / 1e9
        if path in _restless:
            return abs(age) < _QUIET_AGAIN_S
        if abs(age) >= _QUIET_S:
            return False
        time.sleep(min(_QUIET_S - age, _QUIET_S))
        return _last_change(path) != latest
    except Exception as exc:
        logger.warning("Could not tell whether files in %s are being changed: %s", path, exc)
        return False


def _last_change(path: Path) -> int | None:
    """Return when the newest file with unsaved work was changed, in nanoseconds, or ``None`` without any."""
    status = _collect_status(path)
    names = [*(status[0] if status else ()), *(files_hidden_by_us(path) or ()), *(hidden_edits(path) or ())]
    times: list[int] = []
    for name in names:
        with contextlib.suppress(OSError):  # A deleted file is a change too, but not one that goes on.
            times.append(os.lstat(path / name).st_mtime_ns)
    return max(times, default=None)


def _both(earlier: SalvageResult, later: SalvageResult) -> SalvageResult:
    """Return the result of two salvages of the same worktree."""
    return replace(
        later,
        salvaged=earlier.salvaged or later.salvaged,
        had_changes=earlier.had_changes or later.had_changes,
        branch=later.branch or earlier.branch,
        patch_path=later.patch_path or earlier.patch_path,
        untracked_files=[*earlier.untracked_files, *later.untracked_files],
        errors=[*earlier.errors, *later.errors],
    )


def _git_removes(repo_root: Path, path: Path) -> bool:
    """Let git remove the worktree at *path* unless it has changes."""
    try:
        return run_git(
            # Git asks its own ``status``, and configuration can make that silent about new files.
            ["-c", "status.showUntrackedFiles=all", "worktree", "remove", str(path)],
            repo_root,
            timeout=_REMOVAL_TIMEOUT_S,
        ).ok
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git worktree remove %s: %s", path, exc)
        return False


def _is_saved(repo_root: Path, path: Path, session_id: str) -> bool:
    """Return True when a copy or a commit has everything in *path*, also what was saved there just now."""
    try:
        if not _is_own_checkout(path):
            # An orphan: :func:`prepare_removal` has moved out what it held.
            return _is_only_runner_state(path) and not _has_files(path / ".sdd")
        hidden = hidden_edits(path)
        if hidden is None:
            return False
        with _index_without_hiding_bits(path, hidden) as env:
            status = _collect_status(path, env=env) if env is not None else None
            if env is None or status is None or held_only_here(path) is not None:
                return False
            if not _index_is_copied(repo_root, path, session_id, env):
                return False
            # Once more, because the questions above take time.
            if hidden_edits(path) != hidden:
                return False
            unlisted = files_hidden_by_us(path)
            status = _collect_status(path, env=env)
        if status is None or unlisted is None:
            return False
        names = [name for name in (*status[0], *unlisted) if _has_bytes(path / name)]
        return not _not_copied_yet(repo_root, path, session_id, names)
    except Exception as exc:
        logger.debug("Could not compare %s with its copies: %s", path, exc)
        return False


def _has_files(directory: Path) -> bool:
    return any(files for _root, _dirs, files in os.walk(directory))


def _is_inside(place: Path, directory: Path) -> bool:
    """Return True when *place* is *directory* or is in it, under whatever name."""
    real = place.resolve()
    return any(part.exists() and part.samefile(directory) for part in (real, *real.parents))


def _is_clean_or_on_agent_branch(path: Path, session_id: str) -> bool:
    """Return True when salvage may handle the worktree at *path*; False when git cannot tell."""
    branch, _ = run_git_z(["rev-parse", "--abbrev-ref", "HEAD"], path, timeout=10)
    if branch and _is_branch_of(session_id, branch[0].removesuffix("\n")):
        return True
    return hidden_edits(path) == [] and _collect_status(path) == ([], []) and files_hidden_by_us(path) == []


def _set_aside_runner_state(repo_root: Path, path: Path, session_id: str) -> None:
    """Move ``.sdd`` out of an unregistered directory when it holds any file.

    A name like a runner log's does not prove who wrote the file, and the kept
    logs are deleted after a while, so the copy among them is not enough.
    """
    state = path / ".sdd"
    if not _has_files(state):
        return
    out_dir = _salvage_dir(repo_root, session_id, int(time.time()))
    try:
        state.rename(out_dir / "sdd")
    except OSError:
        out_dir.rmdir()
        raise
    logger.info("Moved the runner state of %s to %s", path, out_dir)


def hidden_edits(checkout: Path) -> list[str] | None:
    """Return tracked files whose changes ``git status`` does not show in *checkout*.

    A file with the skip-worktree or assume-unchanged bit looks clean whatever
    it contains. The comparison runs on a copy of the index without the bits, so
    *checkout* stays as it is. Files a sparse checkout leaves out are not
    edits, and neither is the ``CLAUDE.md`` we generated ourselves.

    Returns:
        Paths relative to *checkout*, or ``None`` when git could not answer.
    """
    listing, stderr = run_git_z(["ls-files", "-v", "-z"], checkout, timeout=_SALVAGE_TIMEOUT_S)
    if listing is None:
        logger.warning("Could not list the files of %s: %s", checkout, stderr)
        return None
    flagged = [item[2:] for item in listing if item[0] == "S" or item[0].islower()]
    present = [name for name in flagged if os.path.lexists(checkout / name)]
    if "CLAUDE.md" in present and claude_md_origin(checkout / "CLAUDE.md") == "generated":
        present.remove("CLAUDE.md")
    if not present:
        return []
    with _index_without_hiding_bits(checkout, present) as env:
        if env is None:
            return None
        changed, _ = run_git_z(
            ["diff", "--name-only", "-z", "--no-ext-diff", "--relative"], checkout, timeout=_SALVAGE_TIMEOUT_S, env=env
        )
    return None if changed is None else [name for name in present if name in set(changed)]


@contextlib.contextmanager
def _index_without_hiding_bits(checkout: Path, names: list[str]) -> Iterator[dict[str, str] | None]:
    """Yield an environment in which git sees changes to *names*, or ``None`` when that failed.

    Works on a copy of the index, so that *checkout* stays as it is.
    """
    if not names:
        yield dict(os.environ)
        return
    index, _ = run_git_z(["rev-parse", "--path-format=absolute", "--git-path", "index"], checkout, timeout=10)
    if not index:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="bernstein-index-") as tmp:
        copy = Path(tmp) / "index"
        try:
            shutil.copyfile(index[0].removesuffix("\n"), copy)
        except OSError as exc:
            logger.warning("Could not read the index of %s: %s", checkout, exc)
            yield None
            return
        env = os.environ | {"GIT_INDEX_FILE": str(copy)}
        yield env if _clear_hiding_bits(checkout, names, env=env) else None


def _clear_hiding_bits(checkout: Path, names: list[str], *, env: dict[str, str] | None = None) -> bool:
    """Make git look at *names* again. Git takes one kind of bit per call."""
    return all(
        run_git_z(["update-index", flag, "-z", "--stdin"], checkout, timeout=_SALVAGE_TIMEOUT_S, names=names, env=env)[
            0
        ]
        is not None
        for flag in ("--no-skip-worktree", "--no-assume-unchanged")
    )


def preserve_runner_logs(repo_root: Path, worktree_path: Path, session_id: str) -> Path | None:
    """Copy a session's runner logs out of *worktree_path* before it is removed.

    Local adapters write ``<session-id>*.log`` and ``<session-id>.manifest.json``
    to ``.sdd/runtime/`` inside the worktree; containers and the runtime bridge
    write ``<session-id>.log`` to ``.sdd/logs/``. Both names can exist at once,
    so the second kind is kept in a ``logs/`` subdirectory.

    Calling this again picks up what was written since the previous copy. A file
    with other contents is never overwritten; the new copy then gets a number.

    Args:
        repo_root: Repository root that receives the copies.
        worktree_path: Worktree about to be removed.
        session_id: Agent session identifier (used for file and directory names).

    Returns:
        ``.sdd/runtime/agent_logs/<session-id>/`` under *repo_root* when it
        holds at least one of the files, ``None`` otherwise.
    """
    stem = glob.escape(session_id)
    runtime = worktree_path / ".sdd" / "runtime"
    dest_dir = repo_root / _AGENT_LOGS_DIR_REL / session_id
    targets = [(src, dest_dir / src.name) for src in runtime.glob(f"{stem}*.log")]
    targets += [(src, dest_dir / src.name) for src in runtime.glob(f"{stem}.manifest.json")]
    targets += [(src, dest_dir / "logs" / src.name) for src in (worktree_path / ".sdd" / "logs").glob(f"{stem}*.log")]
    # A link to a pipe or the like is no log, and reading it would block.
    targets = [(src, dest) for src, dest in targets if src.is_file()]
    tracked = tracked_files(repo_root) if targets else None
    copied: list[str] = []
    for src, dest in targets:
        try:
            if not _copy_beside(src, dest, tracked):
                continue
        except OSError as exc:
            logger.warning("Could not keep log %s of session %s: %s", src.name, session_id, exc)
            continue
        copied.append(src.name)
    if copied:
        logger.info(
            "Preserved %d runner log/manifest file(s) for session %s: %s -> %s",
            len(copied),
            session_id,
            ", ".join(sorted(copied)),
            dest_dir,
        )
    return dest_dir if any(dest.exists() for _src, dest in targets) else None


def _copy_beside(src: Path, dest: Path, tracked: TrackedFiles | None) -> bool:
    """Copy *src* to *dest*, or to a numbered name next to it when *dest* holds something else.

    A log only grows, so an earlier copy that the new one begins with may be
    replaced: no byte of it is lost. Not when it is one of the *tracked* files,
    or when those are unknown.

    Returns:
        False when a copy with the same bytes is there already.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in itertools.count(1):
        target = dest if attempt == 1 else dest.with_name(f"{dest.stem}-{attempt}{dest.suffix}")
        if os.path.lexists(target):
            if target.is_symlink() or not target.is_file():
                continue
            if filecmp.cmp(src, target, shallow=False):
                return False
            if tracked is None or tracked.overlaps(target) or not _begins_with(src, target):
                continue
        # Written aside first, so that a full disk does not cost the earlier copy.
        handle, temporary = tempfile.mkstemp(prefix=f".{dest.name}-", dir=dest.parent)
        os.close(handle)
        try:
            shutil.copy2(src, temporary)
            os.replace(temporary, target)
        except OSError:
            Path(temporary).unlink(missing_ok=True)
            raise
        return True
    raise AssertionError("unreachable")


def _begins_with(longer: Path, shorter: Path) -> bool:
    """Return True when the bytes of *shorter* are the first bytes of *longer*."""
    with longer.open("rb") as whole, shorter.open("rb") as start:
        while block := start.read(1 << 20):
            if whole.read(len(block)) != block:
                return False
    return True


def _unsaved(reason: str) -> SalvageResult:
    return SalvageResult(salvaged=False, had_changes=True, errors=[reason])


def held_only_here(worktree_path: Path) -> str | None:
    """Return why neither a diff nor a commit would save all of the worktree, or ``None``.

    Raises ``OSError`` when that cannot be told.
    """
    inner = _repository_with_unsaved_work(worktree_path)
    if inner is not None:
        return f"the separate repository {inner!r} in it may hold work that is nowhere else"
    return _unfinished(worktree_path)


def _not_for_a_commit(worktree_path: Path, changed: list[str]) -> str | None:
    """Return why the changes of a worktree cannot be committed as a whole, or ``None``.

    A commit removes nothing. So only what it would record matters: of a
    submodule that is a link to its current commit. Other people cannot follow
    that link when the commit is nowhere else. Other repositories inside the
    worktree are left out of the commit, see :attr:`SalvageResult.leave_out`.
    """
    for name in changed:
        inner = worktree_path / name
        if name.endswith("/") or not os.path.lexists(inner / ".git"):
            continue
        entry, _ = run_git_z(
            ["--literal-pathspecs", "ls-files", "--stage", "-z", "--", name], worktree_path, timeout=10
        )
        if not entry or not entry[0].startswith("160000 "):
            return f"separate repositories inside the worktree: {[name]}"
        current, _ = run_git_z(["rev-parse", "HEAD"], inner, timeout=10)
        recorded, _ = run_git_z(["rev-parse", "--verify", "--quiet", f"HEAD:{name}"], worktree_path, timeout=10)
        if (not current or current != recorded) and _has_commits_of_its_own(inner, "HEAD", inside=worktree_path):
            return f"submodule {name!r} is at a commit that is on no remote"
    return _unfinished(worktree_path)


def _unfinished(worktree_path: Path) -> str | None:
    """Return which work git holds for the worktree outside of its files and branches, or ``None``."""
    if _has_autostash(worktree_path):
        return "git has put changes aside until its merge or rebase ends"
    # A detached HEAD: the reflog that still names its commits goes together with the worktree.
    loose, stderr = run_git_z(
        ["rev-list", "-1", "HEAD", "--not", "--branches", "--tags", "--remotes"],
        worktree_path,
        timeout=_SALVAGE_TIMEOUT_S,
    )
    if loose is None:
        return f"git cannot tell whether its commits are on a branch: {stderr}"
    return "it has commits that are on no branch" if loose else None


def salvage_worktree(
    repo_root: Path,
    worktree_path: Path,
    session_id: str,
    *,
    push: bool = True,
    commit: bool = True,
) -> SalvageResult:
    """Capture any uncommitted work from *worktree_path* before it is removed.

    The filesystem copy comes first and has to be complete; otherwise the
    worktree, its index and its branch stay as they are. The salvage branch is
    the easier one to inspect (``git log salvage/<id>``, ``git diff
    main...salvage/<id>``), but it keeps only one version of each file and
    leaves backup files out.

    Args:
        repo_root: Repository root (used to locate ``.sdd/runtime/salvage``).
        worktree_path: Path to the worktree about to be cleaned up.
        session_id: Agent session identifier (used for branch + directory
            names).
        push: When False, skip the ``git push`` step (useful for tests
            and offline runs).
        commit: When False, only make the filesystem copy. No commit hook runs
            then.

    Returns:
        SalvageResult describing what was saved.  Callers should log the
        return value so the operator can find the salvage later.
    """
    if not worktree_path.exists():
        return SalvageResult(salvaged=False, had_changes=False, errors=["worktree path does not exist"])

    try:
        saved, hidden = _save_copy(
            repo_root, worktree_path, session_id, refuse=lambda path, _changed: held_only_here(path)
        )
    except Exception as exc:
        logger.warning("salvage: could not save the work of %s: %s", session_id, exc)
        return _unsaved(str(exc))
    if not saved.salvaged:
        return saved  # Without a copy the worktree stays, and so does its branch.
    if not saved.changed_files:
        # Only files that we hide from git, so there is nothing to commit.
        logger.warning("Saved files of session %s that git was told to ignore: %s", session_id, saved.patch_path)
        return saved

    if not commit:
        logger.warning("Saved the uncommitted work of session %s: %s", session_id, saved.patch_path)
        return saved

    # The branch, which is easier to work with.
    errors = saved.errors.copy()
    branch: str | None = None
    pushed = False
    if hidden and not _clear_hiding_bits(worktree_path, hidden):
        errors.append("branch path: git could not unhide the changed files")
    else:
        try:
            branch, pushed, branch_errors = _try_salvage_branch(
                worktree_path, repo_root, session_id, push=push, leave_out=saved.leave_out
            )
            errors.extend(branch_errors)
        except Exception as exc:
            logger.warning("salvage: branch path failed for %s: %s", session_id, exc)
            errors.append(f"branch path: {exc}")

    logger.warning(
        "Salvaged uncommitted work for session %s: branch=%s pushed=%s patch=%s untracked=%d",
        session_id,
        branch,
        pushed,
        saved.patch_path,
        len(saved.untracked_files),
    )
    return replace(saved, branch=branch, branch_pushed=pushed, errors=errors, committed=branch is not None)


def save_before_commit(repo_root: Path, worktree_path: Path, session_id: str) -> SalvageResult:
    """Copy the uncommitted work of a worktree that the caller will commit as a whole.

    ``git add -A`` replaces the version that was staged, ends a merge conflict
    and may normalize line endings. Commit only when the result is ``salvaged``,
    and without what its ``leave_out`` names. Never raises.

    An agent without a worktree works in *repo_root* itself, which can be a
    directory inside a checkout. A caller that commits there passes the same
    path twice.
    """
    try:
        shared = worktree_path == repo_root
        checkout = _top_level(repo_root) if shared else worktree_path
        # In a directory that is no worktree, git would commit in the checkout around it.
        if (
            checkout is None
            or not is_registered(checkout, registered_worktrees(repo_root) or ())
            or not _is_worktree_of(repo_root, checkout)
        ):
            return _unsaved("it is not a worktree of this repository")
        return _save_copy(repo_root, checkout, session_id, refuse=None if shared else _not_for_a_commit)[0]
    except Exception as exc:
        logger.warning("Could not copy the work in %s", worktree_path, exc_info=True)
        return _unsaved(str(exc))


def project_of(worktree_path: Path) -> Path | None:
    """Return the project that the agent in *worktree_path* works for, or ``None`` when git cannot tell.

    That is *worktree_path* itself when the agent got no worktree. A project can
    be a directory inside a checkout, so the main checkout is not always it.
    """
    output, _ = run_git_z(["worktree", "list", "--porcelain"], worktree_path, timeout=10)
    if not output or not output[0].startswith("worktree "):
        return None
    base = worktree_path.parent
    if base.name == "worktrees" and base.parent.name == ".sdd":
        return base.parent.parent
    main = Path(output[0].split("\n", 1)[0].removeprefix("worktree "))
    top = _top_level(worktree_path)
    return worktree_path if top is not None and same_directory(top, main) else main


def left_out_of_the_branch(worktree_path: Path, session_id: str) -> list[str] | None:
    """Return what a merge of the agent's branch does not take from the worktree, or ``None`` when git cannot tell.

    Changes that git does not show are among it, because no commit has them.
    Backup files are left out on purpose, and new files inside a submodule are
    not part of this repository. Neither is mentioned, and neither is a clone
    that has everything from elsewhere, or state of the runner that we hide.
    """
    records, _ = run_git_z(
        [
            *("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=untracked"),
            *("--", "."),
        ],
        worktree_path,
        timeout=_SALVAGE_TIMEOUT_S,
    )
    if records is None:
        return None
    left = [
        name
        for name in (record[3:] for record in records)
        if not name.endswith(_NEVER_COMMITTED)
        and not (name.endswith("/") and not _may_hold_unsaved_work(worktree_path / name, worktree_path))
    ]
    branch = f"refs/heads/{_AGENT_BRANCH_PREFIX}{session_id}"
    # An agent without a worktree has no branch either.
    if run_git_z(["rev-parse", "--verify", "--quiet", branch], worktree_path, timeout=10)[0]:
        loose, _ = run_git_z(["rev-list", "-1", "HEAD", "--not", branch], worktree_path, timeout=_SALVAGE_TIMEOUT_S)
        if loose != []:
            left.append(f"commits that are not on {_AGENT_BRANCH_PREFIX}{session_id}")
        # Only in a worktree. In the main checkout a person can have hidden edits of their own.
        hidden, unlisted = hidden_edits(worktree_path), files_hidden_by_us(worktree_path)
        if hidden is None or unlisted is None:
            return None
        unlisted = [name for name in unlisted if not name.startswith(_NO_PART_OF_A_RESULT)]
        left += [name for name in (*hidden, *unlisted) if not name.endswith(_NEVER_COMMITTED)]
    return left


def _save_copy(
    repo_root: Path,
    worktree_path: Path,
    session_id: str,
    *,
    refuse: Callable[[Path, list[str]], str | None] | None,
) -> tuple[SalvageResult, list[str]]:
    """Write the filesystem copy. Return the result and the files whose changes git hides.

    *refuse* gets the worktree and its changed files, and returns why a copy is
    not enough for what the caller is about to do. When it does not object to a
    new repository inside the worktree, that is left out of the copy.

    Changes nothing in the worktree: when its work cannot be saved it stays, and
    its owner keeps the index bits.
    """
    hidden = hidden_edits(worktree_path)
    unlisted = files_hidden_by_us(worktree_path)
    if hidden is None or unlisted is None:
        return _unsaved("git cannot tell which files are changed"), []
    with _index_without_hiding_bits(worktree_path, hidden) as env:
        status = _collect_status(worktree_path, env=env) if env is not None else None
        if status is None:
            return _unsaved("git cannot tell which files are changed"), hidden
        changed, untracked = status
        clones: list[str] = []
        if refuse is not None:
            reason = refuse(worktree_path, changed)
            if reason is not None:
                return _unsaved(reason), hidden
            clones = [name for name in untracked if name.endswith("/")]
            changed = [name for name in changed if name not in clones]
            untracked = [name for name in untracked if name not in clones]
        unlisted = _not_copied_yet(repo_root, worktree_path, session_id, unlisted)
        untracked = [*untracked, *unlisted]
        if not changed and not unlisted:
            # The common case after a successful run.
            return SalvageResult(salvaged=False, had_changes=False, repositories=clones), hidden
        patch_path, errors = _write_patch_fallback(
            worktree_path, repo_root, session_id, [*changed, *unlisted], untracked, int(time.time()), env=env
        )
    if patch_path is None:
        logger.error(
            "Failed to salvage uncommitted work for session %s - the worktree has to stay. errors=%s",
            session_id,
            errors,
        )
    return (
        SalvageResult(
            salvaged=patch_path is not None,
            had_changes=True,
            patch_path=patch_path,
            untracked_files=untracked,
            errors=errors,
            changed_files=changed,
            repositories=clones,
        ),
        hidden,
    )
