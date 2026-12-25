"""Host git commands on a worktree that a container could write to.

A container gets a task worktree mounted writable, so everything in it is
input. For such a worktree the host takes the git directory from the main
repository and not from the ``.git`` file in the worktree, runs no hook and no
filesystem monitor, and lets git work only with git directories that are inside
the main repository's own. The git processes that such a command starts by
itself in a nested repository stop there before they read a file, whatever the
worktree's ``.gitmodules`` says. Some commands then fail instead.

This relies on how the installed git behaves, so a container gets a worktree
only after a check, once per process, that git does behave that way.

Which worktrees those are is noted in their git directory, which no container
gets. In every other directory the only change is that git ignores replacement
refs and the old grafts file.

``.gitattributes`` in the worktree can select the filter, diff and merge
programs that the host's git settings define, so a container also gets no
worktree while those settings define one other than git-lfs's own and the
``astextplain`` text converter that Git for Windows ships. The check does not
cover programs that other host settings name.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

logger = logging.getLogger(__name__)

CONTAINED_MARK_FILENAME = "bernstein-contained"

# The mark is also a settings file: it takes back the value in ``_REFUSE``.
_MARK_CONTENT = "[core]\n\tcommitGraph = true\n"
# Not a boolean, so a git that reads its index with this value stops.
_REFUSE = ("core.commitGraph", "refused-git-directory-outside-the-project")

_SETTINGS = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("diff.ignoreSubmodules", "dirty"),
    ("diff.submodule", "short"),
    ("status.submoduleSummary", "false"),
    ("submodule.recurse", "false"),
)
_OPTIONS_WITH_VALUE = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace"})

# The settings whose programs ``.gitattributes`` can select, and ``diff.external``.
_DRIVER_SETTINGS = (
    r"^(filter\..*\.(clean|smudge|process)|diff\..*\.(command|textconv)|diff\.external|merge\..*\.driver)$"
)
# What ``git lfs install`` writes, and what Git for Windows has in its system settings.
_ACCEPTED_DRIVERS = frozenset(
    {
        ("diff.astextplain.textconv", "astextplain"),
        ("filter.lfs.clean", "git-lfs clean -- %f"),
        ("filter.lfs.smudge", "git-lfs smudge -- %f"),
        ("filter.lfs.smudge", "git-lfs smudge --skip -- %f"),
        ("filter.lfs.process", "git-lfs filter-process"),
        ("filter.lfs.process", "git-lfs filter-process --skip"),
    }
)

# Set once the installed git has passed ``_stays_out_of_nested_repositories``.
_git_checked = False


def _places(directory: Path) -> list[Path]:
    """Return *directory* as given and with its links resolved."""
    given = Path(os.path.abspath(directory))
    real = Path(os.path.realpath(directory))
    return [given] if given == real else [given, real]


def _pointed_git_directory(checkout: Path) -> Path | None:
    """Return the git directory that the ``.git`` file of *checkout* names."""
    try:
        return checkout / (checkout / ".git").read_text("utf-8").removeprefix("gitdir:").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _is_main_git_directory(git_dir: Path) -> bool:
    """Tell whether *git_dir* is a repository's own, not the one of a linked worktree."""
    return (git_dir / "HEAD").is_file() and not os.path.lexists(git_dir / "commondir")


def _git_directory_of_main(checkout: Path) -> Path | None:
    """Return the git directory that the worktrees of *checkout* are registered in, if it has one."""
    dot_git = checkout / ".git"
    if dot_git.is_dir():
        return dot_git
    git_dir = _pointed_git_directory(checkout)
    if git_dir is None or _is_main_git_directory(git_dir):
        # A checkout that keeps its git directory elsewhere, a submodule for one.
        return git_dir
    try:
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


def _write_mark(git_dir: Path) -> Path | None:
    """Write the mark into *git_dir*, and return it if there was none before."""
    mark = git_dir / CONTAINED_MARK_FILENAME
    content = _MARK_CONTENT.encode()
    try:
        current = mark.read_bytes()
    except FileNotFoundError:
        current = None
    if current == content:
        return None
    # Renamed into place: a host git command must not see half of it.
    draft = mark.with_name(f"{mark.name}.{os.getpid()}")
    draft.write_bytes(content)
    draft.replace(mark)
    return mark if current is None else None


def _older_than_2_31(version: str) -> bool:
    found = re.search(r"(\d+)\.(\d+)", version)
    return found is not None and (int(found[1]), int(found[2])) < (2, 31)


def _stays_out_of_nested_repositories(scratch: Path) -> bool:
    """Try the protection on a throwaway repository made in *scratch*.

    The nested repository there names a filter that only writes a file, so a
    git that enters it leaves that file behind.
    """
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_") or name == "GIT_EXEC_PATH"}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    for who in ("AUTHOR", "COMMITTER"):
        env.update({f"GIT_{who}_NAME": "check", f"GIT_{who}_EMAIL": "check@example.invalid"})

    def setup(cwd: Path, *args: str) -> str:
        command = ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "commit.gpgSign=false", *args]
        done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=True, timeout=30)
        return done.stdout.strip()

    main = scratch / "main"
    worktree = main / "worktree"
    nested = worktree / "nested"
    marker = scratch / "entered"

    setup(scratch, "init", "-q", "--template=", str(main))
    setup(main, "commit", "-q", "--allow-empty", "-m", "check")
    setup(main, "worktree", "add", "-q", "--detach", str(worktree))
    registered = main / ".git" / "worktrees" / "worktree"
    _write_mark(registered)

    def wrapped(*args: str, check: bool = False) -> int:
        # The same clean environment: what this process inherited must not decide the outcome.
        prepared, extra = agent_git(args, worktree, env)
        command = ["git", *prepared]
        return subprocess.run(command, cwd=worktree, capture_output=True, check=check, timeout=30, **extra).returncode

    wrapped("status", "--porcelain", check=True)

    setup(scratch, "init", "-q", "--template=", str(nested))
    (nested / "file").write_text("a\n")
    setup(nested, "add", "file")
    setup(nested, "commit", "-q", "-m", "check")
    head = setup(nested, "rev-parse", "HEAD")
    setup(worktree, "update-index", "--add", "--cacheinfo", f"160000,{head},nested")
    setup(nested, "config", "filter.check.clean", f"echo ran > {shlex.quote(marker.as_posix())}; cat")
    (nested / ".gitattributes").write_text("file filter=check\n")
    # Same size, another time: git has to read the file again to compare it.
    (nested / "file").write_text("b\n")
    os.utime(nested / "file", (1, 1))

    return wrapped("diff-files") != 0 and not marker.exists()


def _check_git() -> None:
    """Make sure, once per process, that the installed git honours the protection.

    Raises:
        OSError: When it does not, or when that could not be found out.
    """
    global _git_checked
    if _git_checked:
        return
    version = "an unknown git version"
    try:
        version = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, check=True, timeout=30
        ).stdout.strip()
        with tempfile.TemporaryDirectory(prefix="bernstein-git-check-") as scratch:
            passed = _stays_out_of_nested_repositories(Path(os.path.realpath(scratch)))
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None) or exc
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace").strip()
        raise OSError(f"could not check that host git is safe to use with {version}: {detail}") from exc
    if not passed:
        advice = "; install git 2.31 or later" if _older_than_2_31(version) else ""
        raise OSError(f"{version} does not keep host git out of nested repositories in a container worktree{advice}")
    _git_checked = True


def _check_drivers(worktree: Path, git_dir: Path) -> None:
    """Make sure the host's git settings define no program a worktree could select.

    Raises:
        OSError: When they do, or when they could not be read.
    """
    # Variables that would make ``git config`` read other settings than the
    # commands on the worktree do.
    ignored = {"GIT_CONFIG", "GIT_COMMON_DIR", "GIT_NAMESPACE"}
    env = {name: value for name, value in os.environ.items() if name not in ignored}
    env.update(GIT_DIR=str(git_dir), GIT_WORK_TREE=str(worktree))
    # ``agent_git`` drops ``GIT_CONFIG_PARAMETERS`` and other host calls inherit
    # it. It can add a driver for those, or hide one from these, so look both ways.
    views = [env]
    if "GIT_CONFIG_PARAMETERS" in env:
        views.append({name: value for name, value in env.items() if name != "GIT_CONFIG_PARAMETERS"})

    command = ["git", "config", "--null", "--get-regexp", _DRIVER_SETTINGS]
    refused: set[str] = set()
    for view in views:
        try:
            listing = subprocess.run(command, cwd=worktree, env=view, capture_output=True, check=False, timeout=30)
        except subprocess.SubprocessError as exc:
            raise OSError(f"could not read the git settings: {exc}") from exc
        # 1: no setting matches.
        if listing.returncode not in (0, 1):
            raise OSError(f"could not read the git settings: {listing.stderr.decode(errors='replace').strip()}")
        # The last value of a setting is the one git uses.
        settings: dict[str, str] = {}
        for record in listing.stdout.split(b"\0"):
            if record:
                key, _, value = os.fsdecode(record).partition("\n")
                settings[key] = value
        refused.update(key for key, value in settings.items() if value and (key, value) not in _ACCEPTED_DRIVERS)

    found = sorted(refused)
    if env.get("GIT_EXTERNAL_DIFF"):
        found.append("GIT_EXTERNAL_DIFF")
    if found:
        raise OSError(
            "the host's git settings define programs that .gitattributes in a worktree can select "
            f"({', '.join(found)}); only git-lfs's own and Git for Windows' astextplain are accepted"
        )


def mark_contained(workspace: Path) -> Path | None:
    """Note that a container gets *workspace*. Call this before the container starts.

    Returns:
        The file created by this call, or ``None`` when there was none to
        create: it was there already, or *workspace* is not a linked worktree.

    Raises:
        OSError: When the note cannot be written, when *workspace* is a linked
            worktree whose registration is not found, when the installed git
            does not pass the check, or when the host's git settings define a
            program that the worktree could select.
    """
    root = Path(os.path.realpath(workspace))
    if not (root / ".git").is_file():
        return None
    git_dir = next((found for worktree, found in _registered_worktrees(root) if worktree == root), None)
    if git_dir is None:
        pointed = _pointed_git_directory(root)
        if pointed is not None and _is_main_git_directory(pointed):
            return None
        raise OSError(f"{root} is not registered as a worktree of a repository above it")
    _check_git()
    _check_drivers(root, git_dir)
    return _write_mark(git_dir)


def _inside_main_repository(git_dir: Path) -> tuple[str, str]:
    """Return the setting that allows git directories below the main repository's.

    Settings from the environment reach every git that a command starts, and
    win over what a repository says itself. *git_dir* is
    ``<main>/worktrees/<name>``.
    """
    pattern = re.sub(r"([\\*?\[])", r"\\\1", git_dir.parent.parent.as_posix())
    return f"includeIf.gitdir:{pattern}/**.path", str(git_dir / CONTAINED_MARK_FILENAME)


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


class GitRunKwargs(TypedDict, total=False):
    """Keyword arguments :func:`agent_git` adds to a subprocess call."""

    env: dict[str, str]


def agent_git(
    args: Sequence[str],
    cwd: Path | str,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str], GitRunKwargs]:
    """Prepare a host git command that runs in *cwd*.

    Args:
        args: Arguments after ``git``.
        cwd: Directory the command runs in, or the one it names with ``-C``.
        env: Complete environment for the child. ``None`` inherits ours.

    Returns:
        The arguments to use, and the keyword arguments to add to the
        subprocess call. Git then ignores ``refs/replace`` and the grafts file
        everywhere: both show other content or another history than the commits
        have, so a check could read something else than what a merge brings in.
        The rest changes only in a contained worktree.
    """
    child = dict(os.environ if env is None else env)
    # Empty, because git prints a hint for any grafts file that it can open.
    child.update(GIT_NO_REPLACE_OBJECTS="1", GIT_GRAFT_FILE="")
    entry = contained_worktree(cwd)
    if entry is None:
        return list(args), {"env": child}
    root, git_dir = entry

    # ``GIT_CONFIG_PARAMETERS`` wins over the numbered settings below.
    dropped = ("GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_CONFIG_PARAMETERS")
    for name in dropped + (("GIT_INDEX_FILE",) if env is None else ()):
        child.pop(name, None)
    child["GIT_DIR"] = str(git_dir)
    child["GIT_WORK_TREE"] = str(root)
    first = int(child.get("GIT_CONFIG_COUNT") or 0)
    # The order counts: what is included has to come after what it takes back.
    settings = (*_SETTINGS, _REFUSE, _inside_main_repository(git_dir))
    for number, (key, value) in enumerate(settings, start=first):
        child[f"GIT_CONFIG_KEY_{number}"] = key
        child[f"GIT_CONFIG_VALUE_{number}"] = value
    child["GIT_CONFIG_COUNT"] = str(first + len(settings))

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
