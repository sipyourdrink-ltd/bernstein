"""Salvage uncommitted agent work before worktree cleanup.

When an agent fails, is killed, or its worktree is otherwise reaped while it
still has dirty state, ``git worktree remove --force`` silently discards the
work.  Diffs and untracked files are lost - not even ``git reflog`` can
recover them because no ref ever pointed at the work.

This module adds a lightweight pre-cleanup step that captures any dirty
state into a durable location *before* the worktree is removed:

1. ``salvage/<session-id>`` branch created in the repo with a WIP commit
   containing every tracked modification + untracked file (except
   ``.gitignore`` matches).  Preferred path - the branch is easy to inspect
   with ``git log`` / ``git diff`` and ``git checkout``.
2. A filesystem fallback writes the diff and untracked files to
   ``.sdd/runtime/salvage/<session-id>-<timestamp>/`` whether the branch
   push succeeds, fails or is disabled.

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
import filecmp
import glob
import itertools
import json
import logging
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from bernstein.core.git.git_basic import run_git, run_git_z
from bernstein.core.git.worktree_claude_md import claude_md_origin

logger = logging.getLogger(__name__)

_SALVAGE_DIR_REL = ".sdd/runtime/salvage"
_AGENT_LOGS_DIR_REL = ".sdd/runtime/agent_logs"
_SALVAGE_BRANCH_PREFIX = "salvage/"
# Worktree branches are named ``agent/<session-id>`` (core/git/worktree.py:1066).
_AGENT_BRANCH_PREFIX = "agent/"
_SALVAGE_TIMEOUT_S = 30
# Backup and editor leftovers never enter a salvage commit (#6539).
SALVAGE_EXCLUDE_PATHSPECS: tuple[str, ...] = (":(exclude)*.bak", ":(exclude)*.orig", ":(exclude)*~")

# What :func:`prepare_removal` has already said, so that periodic hygiene does not repeat it.
_reported: set[str] = set()


@dataclass(frozen=True)
class SalvageResult:
    """Outcome of a salvage attempt.

    Attributes:
        salvaged: True if dirty state was present and at least one location
            holds all of it.
        had_changes: True if the worktree had uncommitted or untracked
            changes at the time of salvage.  ``salvaged`` implies
            ``had_changes`` but not vice-versa (dirty state could fail to
            be captured anywhere).
        branch: Name of the salvage branch created (if any).
        branch_pushed: True if the salvage branch was successfully pushed
            to the remote.
        patch_path: Filesystem path to the saved diff, if the patch
            fallback was used.  ``None`` when only the branch path was
            used.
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


def _collect_status(worktree_path: Path) -> tuple[list[str], list[str]] | None:
    """Return ``(changed, untracked)`` paths of the worktree, or ``None`` when git could not answer.

    *changed* includes *untracked*. ``.gitignore`` matches are in neither. A
    repository inside the worktree is one entry that ends with a slash.
    """
    records, stderr = run_git_z(
        ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"],
        worktree_path,
        timeout=_SALVAGE_TIMEOUT_S,
    )
    if records is None:
        logger.warning("git status failed in %s: %s", worktree_path, stderr)
        return None
    return [record[3:] for record in records], [record[3:] for record in records if record.startswith("?? ")]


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
    untracked_files: list[str],
    ts: int,
) -> tuple[Path, list[str]]:
    """Dump the worktree's dirty state to a filesystem salvage directory.

    Must run *before* the branch path, which commits the work and leaves
    ``git diff HEAD`` empty. Writes to ``.sdd/runtime/salvage/<id>-<ts>/``:

    - ``diff.patch``: ``git diff --binary HEAD``, written by git itself so that
      no byte is lost in decoding.
    - ``untracked.json``: untracked paths with their bytes in base64, or the
      target when the path is a symbolic link.

    Args:
        worktree_path: Path to the dirty worktree.
        repo_root: Repository root used to resolve the salvage directory.
        session_id: Agent session identifier.
        untracked_files: Untracked paths from :func:`_collect_status`.
        ts: Unix timestamp used in the salvage directory name.

    Returns:
        Tuple of (salvage directory path, errors). Any error means that the
        copy is not complete.
    """
    errors: list[str] = []
    out_dir = _salvage_dir(repo_root, session_id, ts)

    diff_r = run_git(
        ["diff", "--binary", "--no-ext-diff", "--no-textconv", f"--output={out_dir / 'diff.patch'}", "HEAD"],
        worktree_path,
        timeout=_SALVAGE_TIMEOUT_S,
    )
    if not diff_r.ok:
        errors.append(f"git diff HEAD: {diff_r.stderr.strip()}")

    payload: list[dict[str, str]] = []
    for rel in untracked_files:
        src = worktree_path / rel
        try:
            if src.is_symlink():
                payload.append({"path": rel, "link_target": os.readlink(src)})
            else:
                payload.append({"path": rel, "base64": base64.b64encode(src.read_bytes()).decode("ascii")})
        except OSError as exc:
            errors.append(f"read untracked {rel!r}: {exc}")
    (out_dir / "untracked.json").write_text(
        json.dumps({"session_id": session_id, "files": payload}, indent=2), encoding="utf-8"
    )

    # Human-readable marker so operators can spot the salvage at a glance.
    (out_dir / "README.txt").write_text(
        "Salvaged uncommitted worktree state.\n"
        f"session_id: {session_id}\n"
        f"timestamp: {ts}\n"
        f"untracked_count: {len(payload)}\n"
        "\n"
        "Restore with:\n"
        "  git apply diff.patch\n"
        "untracked.json lists the other files: base64 is the content, link_target is where a link points.\n",
        encoding="utf-8",
    )
    return out_dir, errors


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
                    if not (here / name).read_bytes().startswith(b"gitdir:"):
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
        if registered is None or path.is_symlink():
            reason = "it is a link" if registered is not None else "git could not list the worktrees"
        elif path.resolve() in registered:
            preserve_runner_logs(repo_root, path, session_id)
            if agent_branch_only and not _is_clean_or_on_agent_branch(path):
                reason = "it has uncommitted changes and is not on an agent branch"
            else:
                saved = salvage_worktree(repo_root, path, session_id, push=push)
                if saved.salvaged or not saved.had_changes:
                    return saved
                reason = f"its uncommitted work is not saved anywhere else ({'; '.join(saved.errors)})"
        elif _is_only_runner_state(path):
            preserve_runner_logs(repo_root, path, session_id)
            _set_aside_runner_state(repo_root, path, session_id)
            return SalvageResult(salvaged=False, had_changes=False)
        else:
            # Git resolves a command in here to the checkout around it, so salvage cannot help.
            reason = (
                "git does not list it as a worktree and it holds files that may exist nowhere else. "
                "Move out what you need, then delete the directory"
            )
    except Exception as exc:
        logger.warning("Could not save the work in %s", path, exc_info=True)
        reason = f"saving its work failed: {exc}"
    message = f"Keeping {path}: {reason}"
    # Hygiene runs all the time; say it once per process.
    logger.log(logging.DEBUG if message in _reported else logging.WARNING, "%s", message)
    _reported.add(message)
    return None


def _is_clean_or_on_agent_branch(path: Path) -> bool:
    """Return True when salvage may handle the worktree at *path*; False when git cannot tell."""
    branch, _ = run_git_z(["rev-parse", "--abbrev-ref", "HEAD"], path, timeout=10)
    if branch and branch[0].startswith("agent/"):
        return True
    return hidden_edits(path) == [] and _collect_status(path) == ([], [])


def _set_aside_runner_state(repo_root: Path, path: Path, session_id: str) -> None:
    """Move ``.sdd`` out of an unregistered directory unless the kept runner logs are all it holds.

    A file named after the session is not always a log, and its name does not
    prove who wrote it.
    """
    state = path / ".sdd"
    logs = repo_root / _AGENT_LOGS_DIR_REL / session_id
    copies = {state / "runtime": logs, state / "logs": logs / "logs"}
    for root, _dirs, files in os.walk(state):
        for name in files:
            source, copy = Path(root) / name, copies.get(Path(root), state) / name
            if copy != source and copy.is_file() and filecmp.cmp(source, copy, shallow=False):
                continue
            kept = _salvage_dir(repo_root, session_id, int(time.time())) / "sdd"
            state.rename(kept)
            logger.info("Moved the runner state of %s to %s", path, kept)
            return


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
    index, _ = run_git_z(["rev-parse", "--path-format=absolute", "--git-path", "index"], checkout, timeout=10)
    if not index:
        return None
    with tempfile.TemporaryDirectory(prefix="bernstein-index-") as tmp:
        copy = Path(tmp) / "index"
        try:
            shutil.copyfile(index[0].removesuffix("\n"), copy)
        except OSError as exc:
            logger.warning("Could not read the index of %s: %s", checkout, exc)
            return None
        env = os.environ | {"GIT_INDEX_FILE": str(copy)}
        if not _clear_hiding_bits(checkout, present, env=env):
            return None
        changed, _ = run_git_z(
            ["diff", "--name-only", "-z", "--no-ext-diff"], checkout, timeout=_SALVAGE_TIMEOUT_S, env=env
        )
    return None if changed is None else [name for name in present if name in set(changed)]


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

    Calling this again picks up what was written since the previous copy.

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
    copied: list[str] = []
    for src, dest in targets:
        try:
            if dest.exists() and filecmp.cmp(src, dest):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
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


def salvage_worktree(
    repo_root: Path,
    worktree_path: Path,
    session_id: str,
    *,
    push: bool = True,
) -> SalvageResult:
    """Capture any uncommitted work from *worktree_path* before it is removed.

    The preferred strategy is a salvage branch - it's the easiest to
    inspect (``git log salvage/<id>``, ``git diff main...salvage/<id>``).
    When the branch cannot be pushed to the remote we still keep the
    local ref, *and* we always write a filesystem patch as a belt-and-
    braces fallback so the salvage survives even if the local ref is
    garbage-collected.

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
    errors: list[str] = []

    if not worktree_path.exists():
        return SalvageResult(salvaged=False, had_changes=False, errors=["worktree path does not exist"])

    # Quick status probe - if the worktree is clean we exit immediately with no
    # side effects.  This is the common case for successful agent runs.
    try:
        # The worktree is about to go, so let the steps below see hidden edits too.
        hidden = hidden_edits(worktree_path)
        readable = hidden is not None and (not hidden or _clear_hiding_bits(worktree_path, hidden))
        status = _collect_status(worktree_path) if readable else None
    except Exception as exc:
        logger.warning("salvage: status probe failed for %s: %s", session_id, exc)
        status = None
    if status is None:
        return SalvageResult(salvaged=False, had_changes=True, errors=["git cannot tell which files are changed"])

    changed, untracked = status
    if not changed:
        return SalvageResult(salvaged=False, had_changes=False)

    # Of a repository inside the worktree both a commit and a diff keep only a link, not the files.
    # The worktree stays, so repeated sweeps must not pile up partial copies of it.
    nested = [name for name in changed if os.path.lexists(worktree_path / name / ".git")]
    if nested:
        return SalvageResult(
            salvaged=False, had_changes=True, errors=[f"separate repositories inside the worktree: {nested}"]
        )

    branch: str | None = None
    pushed = False
    patch_path: Path | None = None

    # 1. Filesystem copy first: the branch path commits the work, which empties ``git diff HEAD``.
    #    Cheap insurance - even a successful branch push can be overwritten or force-deleted later.
    patch_complete = False
    try:
        patch_path, patch_errors = _write_patch_fallback(
            worktree_path, repo_root, session_id, untracked, int(time.time())
        )
        errors.extend(patch_errors)
        patch_complete = not patch_errors
    except Exception as exc:
        logger.warning("salvage: patch fallback failed for %s: %s", session_id, exc)
        errors.append(f"patch fallback: {exc}")

    # 2. The branch, which is easier to work with.
    branch_complete = False
    try:
        branch, pushed, branch_errors = _try_salvage_branch(worktree_path, repo_root, session_id, push=push)
        errors.extend(branch_errors)
        # Backup files stay out of the commit, so look at what is left.
        branch_complete = branch is not None and _collect_status(worktree_path) == ([], [])
    except Exception as exc:
        logger.warning("salvage: branch path failed for %s: %s", session_id, exc)
        errors.append(f"branch path: {exc}")

    salvaged = branch_complete or patch_complete

    if salvaged:
        logger.warning(
            "Salvaged uncommitted work for session %s: branch=%s pushed=%s patch=%s untracked=%d",
            session_id,
            branch,
            pushed,
            patch_path,
            len(untracked),
        )
    else:
        logger.error(
            "Failed to salvage uncommitted work for session %s - the worktree has to stay. errors=%s",
            session_id,
            errors,
        )

    return SalvageResult(
        salvaged=salvaged,
        had_changes=True,
        branch=branch,
        branch_pushed=pushed,
        patch_path=patch_path,
        untracked_files=untracked.copy(),
        errors=errors,
    )
