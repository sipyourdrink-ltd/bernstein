"""Git hygiene - mechanical cleanup of worktrees, branches, and stale state.

This module handles ONLY the safe, mechanical operations:
- Removing stale worktree directories that hold nothing but our own state
- Deleting merged agent branches
- Pruning git worktree registry
- Cleaning stale PID files

It does NOT commit, merge, or push - those decisions require an intelligent
agent that can review diffs and make judgment calls. The orchestrator spawns
a dedicated "hygiene" task for that when needed.

Usage::

    from bernstein.core.git.git_hygiene import run_hygiene

    # On startup: clean stale state from prior crashed runs
    run_hygiene(workdir, full=True)

    # Periodically: quick cleanup of accumulated worktrees
    run_hygiene(workdir)
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from bernstein.core.git.git_basic import run_git, tracked_files
from bernstein.core.git.salvage import prepare_removal, registered_worktrees, worktree_directories
from bernstein.core.git.worktree_claude_md import claude_md_origin, restore_claude_md

if TYPE_CHECKING:
    from collections.abc import Callable

    from bernstein.core.git.git_basic import TrackedFiles

logger = logging.getLogger(__name__)

# Hygiene runs every few ticks; one warning per file is enough.
_reported_edited_shims: set[Path] = set()


def _rmtree_windows_safe(path: Path, max_attempts: int = 3) -> bool:
    """Remove a directory tree with Windows file-lock handling.

    On Windows, files may be locked by processes that haven't fully exited,
    antivirus scanning, or editor file watchers. This function:
    1. Tries shutil.rmtree with permission override
    2. Retries with delays for transient locks
    3. Falls back to PowerShell Remove-Item -Force

    Args:
        path: Directory to remove.
        max_attempts: Number of retry attempts (default 3).

    Returns:
        True if the directory was removed, False otherwise.
    """
    if not path.exists():
        return True

    def _onerror(func: Callable[[str], object], fpath: str, exc_info: object) -> None:
        """Handle permission errors by making file writable and retrying."""
        with contextlib.suppress(OSError):
            # Owner-write is sufficient to let the current process delete the
            # file; do not grant group/other write (avoids world-writable).
            os.chmod(fpath, stat.S_IWUSR)
            func(fpath)

    is_windows = sys.platform == "win32"
    attempts = max_attempts if is_windows else 1

    if _rmtree_with_retries(path, _onerror, attempts):
        return True

    if is_windows and path.exists() and _rmtree_powershell_fallback(path):
        return True

    if path.exists():
        logger.warning("Failed to remove %s after %d attempts", path, attempts)
        return False
    return True


def _rmtree_with_retries(
    path: Path,
    onerror: Callable[[Callable[[str], object], str, object], None],
    attempts: int,
) -> bool:
    """Try shutil.rmtree up to *attempts* times, sleeping between retries."""
    for attempt in range(attempts):
        try:
            shutil.rmtree(path, onerror=onerror)
            return True
        except OSError as exc:
            if attempt < attempts - 1:
                time.sleep(1.0)
                logger.debug("Retry %d/%d removing %s: %s", attempt + 1, attempts, path, exc)
    return False


def _rmtree_powershell_fallback(path: Path) -> bool:
    """Last-resort removal via PowerShell on Windows."""
    try:
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Remove-Item -LiteralPath '{path}' -Recurse -Force -ErrorAction SilentlyContinue",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return not path.exists()
    except Exception as exc:
        logger.debug("PowerShell Remove-Item failed for %s: %s", path, exc)
        return False


DEFAULT_TARGET_BRANCH = "main"


def run_hygiene(
    workdir: Path,
    *,
    full: bool = False,
    target_branch: str = DEFAULT_TARGET_BRANCH,
    active_session_ids: frozenset[str] | set[str] | None = None,
    force_unmerged: bool = False,
) -> dict[str, int]:
    """Run git hygiene checks and cleanup.

    Args:
        workdir: Repository root.
        full: If True, run all checks (shutdown mode).
              If False, only quick checks (periodic mode).
        target_branch: Branch that agent work must be merged into before a
            local agent/* branch can be safely deleted. Defaults to ``main``.
        active_session_ids: Session identifiers whose directories and
            branches must be preserved regardless of merge status (branches
            currently being committed to by live agents).
        force_unmerged: **Dangerous.** When True, delete agent branches even
            if they are not merged into ``target_branch``. This is a
            privileged opt-in - automated periodic/bootstrap/shutdown
            cleanup must never set it. Only an explicit CLI command with a
            ``--force`` flag should pass ``True``.

    Returns:
        Dict with counts: worktrees_cleaned, branches_deleted, stash_dropped,
        branches_skipped (unmerged branches left alone for safety).
        stash_dropped is retained for compatibility and is always zero.
    """
    stats: dict[str, int] = {
        "worktrees_cleaned": 0,
        "branches_deleted": 0,
        "branches_skipped": 0,
        "stash_dropped": 0,
    }

    # 1. Clean stale worktrees
    stats["worktrees_cleaned"] = _clean_stale_worktrees(workdir, active_session_ids or frozenset())

    # 2. Delete merged agent branches (preserves unmerged work by default)
    deleted, skipped = _delete_merged_agent_branches(
        workdir,
        target_branch=target_branch,
        active_session_ids=active_session_ids or frozenset(),
        force_unmerged=force_unmerged,
    )
    stats["branches_deleted"] = deleted
    stats["branches_skipped"] = skipped

    # 3. Prune git worktree registry
    run_git(["worktree", "prune"], workdir, timeout=10)

    # 4. Put back the CLAUDE.md that a killed run replaced (issue #4394)
    _restore_shim_claude_md(workdir)

    if full:
        # Stashes belong to the entire repository, including linked worktrees.
        # We cannot establish ownership, so never remove them during hygiene.
        # 5. Clean stale runtime state
        _clean_stale_runtime(workdir)

    total = sum(stats.values())
    if total > 0:
        logger.info(
            "Git hygiene: cleaned %d worktree(s), %d branch(es) deleted, %d branch(es) preserved (unmerged)",
            stats["worktrees_cleaned"],
            stats["branches_deleted"],
            stats["branches_skipped"],
        )

    return stats


def _clean_stale_worktrees(workdir: Path, active_session_ids: frozenset[str] | set[str] = frozenset()) -> int:
    """Remove worktree directories git no longer lists, unless in use or with files we did not write."""
    from bernstein.core.git.worktree import session_in_use

    entries = worktree_directories(workdir / ".sdd" / "worktrees")
    if not entries:
        return 0

    registered = registered_worktrees(workdir)
    if registered is None:
        # Without the list every directory would look stale, live agents' included.
        return 0

    cleaned = 0
    for entry in entries:
        if entry.resolve() in registered:
            continue
        if entry.name in active_session_ids or session_in_use(workdir, entry.name, ignore_own_lock=True):
            continue
        if prepare_removal(workdir, entry, entry.name) is not None and _rmtree_windows_safe(entry):
            cleaned += 1
            logger.debug("Removed stale worktree dir: %s", entry.name)

    return cleaned


def _is_branch_merged(workdir: Path, branch: str, target_branch: str) -> bool:
    """Return True when *branch* is fully contained in *target_branch*.

    Uses ``git merge-base --is-ancestor`` which reports success (exit 0)
    only when every commit on *branch* is reachable from *target_branch* -
    i.e. there is no unmerged work that would be lost by deleting *branch*.

    Args:
        workdir: Repository root.
        branch: Candidate branch name (e.g. ``agent/abc123``).
        target_branch: Integration branch (usually ``main``).

    Returns:
        True iff *branch* is an ancestor of *target_branch*; False when the
        branch still has unique commits or the check could not be run
        (missing target, transient git failure). When in doubt we return
        False - callers must preserve the branch on uncertainty.
    """
    result = run_git(
        ["merge-base", "--is-ancestor", branch, target_branch],
        workdir,
        timeout=10,
    )
    return result.ok


def _session_id_from_branch(branch: str) -> str:
    """Extract the session id suffix from an ``agent/<session>`` branch.

    Args:
        branch: Branch name.

    Returns:
        Portion after the ``agent/`` prefix, or the original branch when it
        does not match the expected layout.
    """
    return branch.removeprefix("agent/")


def _resolve_run_id(workdir: Path | None = None) -> str:
    """Resolve active run id from runtime state or generate a fallback timestamp."""
    if workdir is not None:
        run_id_file = workdir / ".sdd" / "runtime" / "run.id"
        if run_id_file.exists():
            with contextlib.suppress(OSError):
                val = run_id_file.read_text(encoding="utf-8").strip()
                if val:
                    return val
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def safe_force_delete_branch(
    workdir: Path,
    branch: str,
    *,
    target_branch: str = DEFAULT_TARGET_BRANCH,
    run_id: str | None = None,
    is_merged: bool | None = None,
) -> tuple[bool, str | None]:
    """Safely force-delete a git branch, creating a rescue ref if unmerged (#4677).

    Before force-deleting *branch*, checks whether its tip is an ancestor of
    *target_branch*. If it is unmerged, creates a rescue ref at
    ``refs/rescue/<run-id>/<branch>`` so the unmerged work remains recoverable.
    Merged branches are deleted without creating a rescue ref.

    Args:
        workdir: Repository root.
        branch: Branch name to delete (e.g. ``agent/abc123``).
        target_branch: Target branch to check merge ancestry against (defaults to ``main``).
        run_id: Run identifier for the rescue ref namespace. If not provided,
            resolves from runtime state or defaults to a timestamp.
        is_merged: Optional pre-computed ancestry status. If None, checks ancestry
            via ``git merge-base --is-ancestor``.

    Returns:
        ``(deleted, rescue_ref)`` where ``deleted`` is True if the branch was
        successfully removed, and ``rescue_ref`` is the ref string created if
        unmerged (or None if merged/failed).
    """
    merged = is_merged if is_merged is not None else _is_branch_merged(workdir, branch, target_branch)
    rescue_ref: str | None = None

    if not merged:
        eff_run_id = run_id or _resolve_run_id(workdir)
        rescue_ref = f"refs/rescue/{eff_run_id}/{branch}"
        update_res = run_git(["update-ref", rescue_ref, branch], workdir, timeout=10)
        if not update_res.ok:
            logger.warning(
                "Failed to create rescue ref %s for unmerged branch %s: refusing to delete unmerged work",
                rescue_ref,
                branch,
            )
            return False, None
        logger.info("Rescued unmerged branch %s at %s", branch, rescue_ref)

    del_res = run_git(["branch", "-D", branch], workdir, timeout=10)
    if del_res.ok:
        return True, rescue_ref

    logger.warning(
        "Failed to delete agent branch %s: %s",
        branch,
        del_res.stderr.strip() or del_res.stdout.strip(),
    )
    return False, rescue_ref


def _delete_merged_agent_branches(
    workdir: Path,
    *,
    target_branch: str = DEFAULT_TARGET_BRANCH,
    active_session_ids: frozenset[str] | set[str] = frozenset(),
    force_unmerged: bool = False,
) -> tuple[int, int]:
    """Delete local ``agent/*`` branches that are safe to remove.

    A branch is only deleted when ALL of the following hold:

    1. Its session id is NOT in *active_session_ids* (no live agent is
       committing to it).
    2. Every commit on it is already reachable from *target_branch* (i.e.
       ``git merge-base --is-ancestor`` succeeds) - unless *force_unmerged*
       is explicitly True.

    Args:
        workdir: Repository root.
        target_branch: Branch to check ancestry against. Defaults to
            :data:`DEFAULT_TARGET_BRANCH`.
        active_session_ids: Session identifiers whose branches must not be
            touched because live agents are still using them.
        force_unmerged: **Dangerous.** Skip the merge-ancestry check and
            delete unmerged branches too. Reserved for privileged CLI paths
            that explicitly opt in; automated cleanup MUST leave this False.

    Returns:
        ``(deleted_count, skipped_count)`` - skipped counts branches that
        were preserved because they were unmerged or in use.
    """
    result = run_git(["branch", "--list", "agent/*"], workdir, timeout=10)
    if not result.ok or not result.stdout.strip():
        return 0, 0

    deleted = 0
    skipped = 0
    for line in result.stdout.strip().splitlines():
        branch = line.strip().lstrip("* ")
        if not branch.startswith("agent/"):
            continue

        # Guard 1: live agents own these branches - never touch them.
        session_id = _session_id_from_branch(branch)
        if session_id in active_session_ids:
            logger.info(
                "Preserving agent branch %s - session %s is active",
                branch,
                session_id,
            )
            skipped += 1
            continue

        # Guard 2: only delete fully-merged branches unless force was given.
        merged = _is_branch_merged(workdir, branch, target_branch)
        if not merged and not force_unmerged:
            logger.warning(
                "Preserving unmerged agent branch %s - not an ancestor of %s; "
                "pass force_unmerged=True via a privileged CLI path to override",
                branch,
                target_branch,
            )
            skipped += 1
            continue

        if force_unmerged and not merged:
            del_ok, rescue_ref = safe_force_delete_branch(
                workdir,
                branch,
                target_branch=target_branch,
                is_merged=merged,
            )
            if del_ok:
                deleted += 1
                logger.warning(
                    "Force-deleted UNMERGED agent branch %s (rescued at %s)",
                    branch,
                    rescue_ref,
                )
            else:
                skipped += 1
            continue

        del_result = run_git(["branch", "-d", branch], workdir, timeout=10)
        if del_result.ok:
            deleted += 1
            logger.info("Deleted merged agent branch: %s", branch)
        else:
            logger.warning(
                "Failed to delete agent branch %s: %s",
                branch,
                del_result.stderr.strip() or del_result.stdout.strip(),
            )
            skipped += 1

    return deleted, skipped


def clean_runtime(workdir: Path, *patterns: str, signals: bool = False) -> None:
    """Delete what a finished run left under ``.sdd/runtime``; never raises.

    Files that the repository tracks stay. So does a directory with the name of
    one of our files, because we only write files there.

    Args:
        workdir: Repository root.
        patterns: Files to delete, as names or globs relative to ``.sdd/runtime``.
        signals: Delete the ``signals`` directory too.
    """
    runtime = workdir / ".sdd" / "runtime"
    if not os.path.isdir(runtime):
        return
    tracked = tracked_files(workdir)
    if tracked is None:
        return
    for pattern in patterns:
        try:
            # A plain name is not looked up: that would follow a link to a place we may not read.
            leftovers = list(runtime.glob(pattern)) if "*" in pattern else [runtime / pattern]
        except OSError as exc:
            logger.warning("Could not look for %s in %s: %s", pattern, runtime, exc)
            continue
        for path in leftovers:
            _remove_leftover(path, tracked)

    folder = runtime / "signals"
    if not signals or os.path.islink(folder):
        return
    if not tracked.overlaps(folder):
        shutil.rmtree(folder, ignore_errors=True)
        return
    for root, _dirs, files in os.walk(folder):
        for name in files:
            _remove_leftover(Path(root, name), tracked)


def _remove_leftover(path: Path, tracked: TrackedFiles) -> None:
    try:
        if not tracked.overlaps(path) and (path.is_symlink() or not path.is_dir()):
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", path, exc)


def _clean_stale_runtime(workdir: Path) -> None:
    """Remove stale PID files and agent state from prior crashed runs."""
    # The next run writes agents.json again.
    clean_runtime(workdir, "pids/*.pid", "agents.json")


def _restore_shim_claude_md(workdir: Path) -> bool:
    """Put the tracked CLAUDE.md back when a killed run left its own version there (#4394).

    Such a file carries the skip-worktree bit, so ``git status`` does not show it
    and ``git reset --hard`` does not touch it. The bit alone proves nothing: people
    set it to keep local settings, and sparse checkouts set it on every file they
    leave out. The hash Bernstein writes into the file tells that it is ours and
    that nobody changed it since.
    """
    claude_md = workdir / "CLAUDE.md"
    origin = claude_md_origin(claude_md)
    if origin == "edited" and claude_md not in _reported_edited_shims:
        _reported_edited_shims.add(claude_md)
        logger.warning(
            "Keeping %s: a killed run left it there and it was edited since. Save your lines elsewhere, then run: "
            "git update-index --no-skip-worktree CLAUDE.md && git checkout HEAD -- CLAUDE.md",
            claude_md,
        )
    if origin in {"edited", "foreign"} or not restore_claude_md(workdir):
        return False
    logger.info("Restored agent-shim CLAUDE.md to HEAD in %s", workdir)
    return True
