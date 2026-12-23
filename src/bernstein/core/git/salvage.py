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

Code that removes a directory under ``.sdd/worktrees`` calls
:func:`prepare_removal` first and leaves the directory alone when it says no.

``.sdd/`` is ignored by git, so neither step sees the runner log an agent
leaves in its worktree. :func:`preserve_runner_logs` copies that separately.

A failed step is logged and reported, not raised, so cleanup never stops the
orchestrator. It does stop the removal: a worktree whose changes could not be
read or saved completely stays where it is.

The measure is what git itself calls a change. Files that ``.gitignore``
matches go with a registered worktree, as they do in ``git worktree remove``.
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

from bernstein.core.git.git_basic import run_git, run_git_z, tracked_files
from bernstein.core.git.worktree_claude_md import claude_md_origin

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from bernstein.core.git.git_basic import TrackedFiles

logger = logging.getLogger(__name__)

_SALVAGE_DIR_REL = ".sdd/runtime/salvage"
_AGENT_LOGS_DIR_REL = ".sdd/runtime/agent_logs"
_SALVAGE_BRANCH_PREFIX = "salvage/"
# Worktree branches are named ``agent/<session-id>`` (core/git/worktree.py:1066).
_AGENT_BRANCH_PREFIX = "agent/"
_SALVAGE_TIMEOUT_S = 30
# Backup and editor leftovers never enter a salvage commit (#6539).
SALVAGE_EXCLUDE_PATHSPECS: tuple[str, ...] = (":(exclude)*.bak", ":(exclude)*.orig", ":(exclude)*~")

# What :func:`_report_once` has said already.
_reported: set[str] = set()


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
    """

    salvaged: bool
    had_changes: bool
    branch: str | None = None
    branch_pushed: bool = False
    patch_path: Path | None = None
    untracked_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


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


def _is_own_checkout(path: Path) -> bool:
    """Return True when git run in *path* answers for *path* and not for a checkout around it."""
    top, _ = run_git_z(["rev-parse", "--path-format=absolute", "--show-toplevel"], path, timeout=10)
    return bool(top) and Path(top[0].removesuffix("\n")).resolve() == path.resolve()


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
    ours, theirs = (Path(answer[0].removesuffix("\n")).resolve() for answer in common if answer)
    return ours == theirs and _is_own_checkout(path)


def _submodule_with_unsaved_work(checkout: Path) -> str | None:
    """Return the first submodule of *checkout* that may hold something no other place has.

    The history of a submodule goes together with the worktree, so commits
    that are on no remote count as well. So does everything git cannot tell.
    """
    entries, stderr = run_git_z(["ls-files", "--stage", "-z"], checkout, timeout=_SALVAGE_TIMEOUT_S)
    if entries is None:
        raise OSError(f"git could not list the submodules of {checkout}: {stderr}")
    for name in (entry.split("\t", 1)[1] for entry in entries if entry.startswith("160000 ")):
        module = checkout / name
        if not os.path.lexists(module / ".git"):
            # Not set up. Git does not mention files that someone put there.
            if os.path.lexists(module) and (not module.is_dir() or any(module.iterdir())):
                return name
            continue
        if (
            not _is_own_checkout(module)
            or hidden_edits(module) != []
            or _collect_status(module) != ([], [])
            or run_git_z(["rev-list", "-1", "HEAD", "--all", "--not", "--remotes"], module, timeout=_SALVAGE_TIMEOUT_S)[
                0
            ]
            != []
        ):
            return name
        inner = _submodule_with_unsaved_work(module)
        if inner is not None:
            return f"{name}/{inner}"
    return None


def _salvage_dir(repo_root: Path, session_id: str, ts: int) -> Path:
    """Create a new ``.sdd/runtime/salvage/<session-id>-<timestamp>/`` directory."""
    base = repo_root / _SALVAGE_DIR_REL
    base.mkdir(parents=True, exist_ok=True)
    for attempt in itertools.count(1):
        out = base / (f"{session_id}-{ts}" if attempt == 1 else f"{session_id}-{ts}-{attempt}")
        try:
            out.mkdir()
        except FileExistsError:
            continue  # An earlier salvage in the same second.
        return out
    raise AssertionError("unreachable")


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
        diff_r = run_git(
            ["diff", "--binary", "--no-ext-diff", "--no-textconv", f"--output={out_dir / name}", *scope],
            worktree_path,
            timeout=_SALVAGE_TIMEOUT_S,
            env=env,
        )
        if not diff_r.ok:
            errors.append(f"git diff {' '.join(scope)}: {diff_r.stderr.strip()}")

    known_untracked = set(untracked_files)
    # A deleted file has no bytes, and neither has a directory or a pipe in its place.
    modified = [
        name
        for name in changed_files
        if name not in known_untracked and ((worktree_path / name).is_symlink() or (worktree_path / name).is_file())
    ]
    for listing, names in (("untracked.json", untracked_files), ("modified.json", modified)):
        payload: list[dict[str, str]] = []
        for rel in names:
            src = worktree_path / rel
            try:
                if src.is_symlink():
                    payload.append({"path": rel, "link_target": os.readlink(src)})
                else:
                    payload.append({"path": rel, "base64": base64.b64encode(src.read_bytes()).decode("ascii")})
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
        content = subprocess.run(
            ["git", "cat-file", "blob", blob], cwd=checkout, capture_output=True, timeout=_SALVAGE_TIMEOUT_S, check=True
        ).stdout
        versions.append(
            {"path": path, "stage": stage, "mode": mode, "base64": base64.b64encode(content).decode("ascii")}
        )
    return versions


def _try_salvage_branch(
    worktree_path: Path,
    repo_root: Path,
    session_id: str,
    *,
    push: bool,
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
       salvage branch (the worktree is about to be removed anyway).
    4. If enabled, push ``salvage/<id>`` to the remote (best-effort).

    Args:
        worktree_path: Path to the dirty worktree.
        repo_root: Repository root (used to resolve the main repo for
            remote queries if needed - currently unused but kept for
            future extensions).
        session_id: Agent session identifier.
        push: Whether to push the local salvage branch to ``origin``.

    Returns:
        Tuple of (branch name, pushed, errors).  ``branch`` is ``None``
        if the branch could not be created for any reason.
    """
    del repo_root  # reserved for future use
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
    if not current_branch.startswith(_AGENT_BRANCH_PREFIX):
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
    add_r = run_git(["add", "-A", "--", ".", *SALVAGE_EXCLUDE_PATHSPECS], worktree_path, timeout=_SALVAGE_TIMEOUT_S)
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
    push_r = run_git(
        ["push", "--set-upstream", "origin", branch],
        worktree_path,
        timeout=60,
    )
    pushed = push_r.ok
    if not pushed:
        logger.warning(
            "salvage step 4/4 FAILED (git push origin %s): session=%s worktree=%s stderr=%s "
            "-- branch is committed locally but not pushed; filesystem patch fallback still applies",
            branch,
            session_id,
            worktree_path,
            push_r.stderr.strip(),
        )
        errors.append(f"git push origin {branch}: {push_r.stderr.strip()}")
    else:
        logger.info("salvage step 4/4 ok (pushed %s to origin): session=%s", branch, session_id)

    return branch, pushed, errors


def registered_worktrees(repo_root: Path) -> set[Path] | None:
    """Return the real paths git lists as worktrees of *repo_root*.

    ``None`` when git could not answer, which is not the same as "none".
    """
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
    return {Path(line.removeprefix("worktree ")).resolve() for line in records if line.startswith("worktree ")}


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

    def _raise(exc: OSError) -> None:
        raise exc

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
    repo_root: Path, path: Path, session_id: str, *, push: bool = False, agent_branch_only: bool = False
) -> SalvageResult | None:
    """Save what only *path* holds, and tell whether it may be removed.

    Every sweep under ``.sdd/worktrees`` asks here first, so that they agree on
    what is safe to delete. Never raises: when anything cannot be read or
    saved, the answer is no.

    Args:
        repo_root: Repository root that receives the copies.
        path: Directory about to be removed.
        session_id: Agent session identifier.
        push: Also push a salvage branch to ``origin``.
        agent_branch_only: Leave changes on any other branch where they are,
            without a copy. For a sweep that also visits worktrees of people.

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
        elif path.resolve() in registered and _is_worktree_of(repo_root, path):
            preserve_runner_logs(repo_root, path, session_id)
            if agent_branch_only and not _is_clean_or_on_agent_branch(path):
                reason = "it has uncommitted changes and is not on an agent branch"
            else:
                saved = salvage_worktree(repo_root, path, session_id, push=push)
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


def _is_inside(place: Path, directory: Path) -> bool:
    """Return True when *place* is *directory* or is in it, under whatever name."""
    real = place.resolve()
    return any(part.exists() and part.samefile(directory) for part in (real, *real.parents))


def _is_clean_or_on_agent_branch(path: Path) -> bool:
    """Return True when salvage may handle the worktree at *path*; False when git cannot tell."""
    branch, _ = run_git_z(["rev-parse", "--abbrev-ref", "HEAD"], path, timeout=10)
    if branch and branch[0].startswith("agent/"):
        return True
    return hidden_edits(path) == [] and _collect_status(path) == ([], [])


def _set_aside_runner_state(repo_root: Path, path: Path, session_id: str) -> None:
    """Move ``.sdd`` out of an unregistered directory when it holds any file.

    A name like a runner log's does not prove who wrote the file, and the kept
    logs are deleted after a while, so the copy among them is not enough.
    """
    state = path / ".sdd"
    if not any(files for _root, _dirs, files in os.walk(state)):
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


def _held_only_here(worktree_path: Path, changed: list[str]) -> str | None:
    """Return why neither a diff nor a commit would save all of the worktree, or ``None``."""
    module = _submodule_with_unsaved_work(worktree_path)
    if module is not None:
        return f"submodule {module!r} may hold work that is nowhere else"
    # Of a repository inside the worktree both a commit and a diff keep only a link, not the files.
    nested = [name for name in changed if os.path.lexists(worktree_path / name / ".git")]
    if nested:
        return f"separate repositories inside the worktree: {nested}"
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

    Returns:
        SalvageResult describing what was saved.  Callers should log the
        return value so the operator can find the salvage later.
    """
    if not worktree_path.exists():
        return SalvageResult(salvaged=False, had_changes=False, errors=["worktree path does not exist"])

    try:
        saved, hidden = _save_copy(repo_root, worktree_path, session_id)
    except Exception as exc:
        logger.warning("salvage: could not save the work of %s: %s", session_id, exc)
        return _unsaved(str(exc))
    if not saved.salvaged:
        return saved  # Without a copy the worktree stays, and so does its branch.

    # The branch, which is easier to work with.
    errors = saved.errors.copy()
    branch: str | None = None
    pushed = False
    if hidden and not _clear_hiding_bits(worktree_path, hidden):
        errors.append("branch path: git could not unhide the changed files")
    else:
        try:
            branch, pushed, branch_errors = _try_salvage_branch(worktree_path, repo_root, session_id, push=push)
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
    return replace(saved, branch=branch, branch_pushed=pushed, errors=errors)


def save_before_commit(repo_root: Path, worktree_path: Path, session_id: str) -> SalvageResult:
    """Copy the uncommitted work of a worktree that the caller will commit as a whole.

    ``git add -A`` replaces the version that was staged, ends a merge conflict
    and may normalize line endings. Commit only when the result is ``salvaged``.
    Never raises.
    """
    try:
        place = worktree_path.resolve()
        # In a directory that is no worktree, git would commit in the checkout around it.
        if (
            place == repo_root.resolve()
            or place not in (registered_worktrees(repo_root) or ())
            or not _is_worktree_of(repo_root, worktree_path)
        ):
            return _unsaved("it is not a linked worktree of this repository")
        return _save_copy(repo_root, worktree_path, session_id)[0]
    except Exception as exc:
        logger.warning("Could not copy the work in %s", worktree_path, exc_info=True)
        return _unsaved(str(exc))


def _save_copy(repo_root: Path, worktree_path: Path, session_id: str) -> tuple[SalvageResult, list[str]]:
    """Write the filesystem copy. Return the result and the files whose changes git hides.

    Changes nothing in the worktree: when its work cannot be saved it stays, and
    its owner keeps the index bits.
    """
    hidden = hidden_edits(worktree_path)
    if hidden is None:
        return _unsaved("git cannot tell which files are changed"), []
    with _index_without_hiding_bits(worktree_path, hidden) as env:
        status = _collect_status(worktree_path, env=env) if env is not None else None
        if status is None:
            return _unsaved("git cannot tell which files are changed"), hidden
        changed, untracked = status
        reason = _held_only_here(worktree_path, changed)
        if reason is not None:
            return _unsaved(reason), hidden
        if not changed:
            # The common case after a successful run.
            return SalvageResult(salvaged=False, had_changes=False), hidden
        patch_path, errors = _write_patch_fallback(
            worktree_path, repo_root, session_id, changed, untracked, int(time.time()), env=env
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
        ),
        hidden,
    )
