"""WorktreeManager - git worktree lifecycle for agent session isolation.

Each spawned agent gets its own git worktree at .sdd/worktrees/{session_id}
on a branch named agent/{session_id}. This eliminates file-level conflicts
between concurrent agents working in the same repository.

Usage::

    mgr = WorktreeManager(repo_root=Path("."))
    worktree_path = mgr.create("session-abc123")
    # ... spawn agent in worktree_path ...
    mgr.cleanup("session-abc123")
"""

from __future__ import annotations

import json
import logging
import os
import re as _re
import shutil
import stat
import subprocess
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.git.git_basic import run_git, run_git_z, tracked_files
from bernstein.core.git.git_ops import branch_delete, worktree_add, worktree_list, worktree_remove
from bernstein.core.git.git_pr import _MERGE_DENY_EXACT, _MERGE_DENY_PREFIXES
from bernstein.core.git.own_files import record_own_file
from bernstein.core.git.salvage import (
    LOCAL_EXCLUDES_FILENAME,
    SalvageResult,
    made_by_us,
    mark_as_ours,
    prune_worktrees,
    push_salvage_branch,
    remove_worktree,
    same_directory,
    worktree_directories,
)
from bernstein.core.git.worktree_isolation import validate_worktree_isolation
from bernstein.core.persistence.file_locks import cross_process_lock
from bernstein.core.platform_compat import IS_WINDOWS, process_alive, robust_rmtree

if TYPE_CHECKING:
    import threading
    from collections.abc import Iterator, Sequence

logger = logging.getLogger(__name__)

_WORKTREE_BASE = ".sdd/worktrees"
_SETUP_COMMAND_TIMEOUT_S = 300  # 5 minutes max for setup commands

# Graveyard for unmerged commits rescued from crashed agents.
_GRAVEYARD_DIR_REL = ".sdd/graveyard"
_GRAVEYARD_REF_PREFIX = "refs/graveyard/"
_GRAVEYARD_GIT_TIMEOUT_S = 30
_GRAVEYARD_DEFAULT_PURGE_DAYS = 14

# Local (never-committed) exclude injection (#3017).
_LOCAL_EXCLUDE_GIT_TIMEOUT_S = 10


@dataclass(frozen=True)
class WorktreeSetupConfig:
    """Configuration for environment setup after worktree creation.

    Applied immediately after ``git worktree add`` so the agent process
    finds a fully-provisioned checkout instead of a bare tree.

    Attributes:
        symlink_dirs: Directory names or relative paths to symlink from
            repo_root into the worktree.  Useful for large, read-heavy
            directories like ``node_modules``, ``.venv``, ``dist/``, or
            ``build/`` that are expensive to recreate per worktree.

            **OS caveats:**

            - **macOS / Linux:** Symlinks work natively with no restrictions.
            - **Windows:** Requires Developer Mode enabled or Administrator
              privileges to create symlinks.  When unavailable, ``OSError``
              is caught and logged as a warning - the worktree remains usable
              without the symlinked directories (agents may need to reinstall
              dependencies, increasing setup time).
            - **Cross-filesystem:** On Windows, symlinks across different
              drives (e.g. ``C:`` → ``D:``) need special privileges and may
              fail with ``EXDEV``.  On Unix, cross-device symlinks are
              supported by the kernel, so this is not an issue.
            - **Mixed-OS teams:** If the same repo is shared between macOS
              and Windows agents, expect different behavior.  Windows agents
              without symlink support will duplicate directories, consuming
              additional disk space and setup time.

        copy_files: File names (relative to repo root) to copy into the
            worktree.  Suitable for ``.env`` files that should not be shared
            via symlink (each agent may write its own port/secret overrides).
        sparse_paths: Paths to include when using git sparse-checkout for
            the worktree.  When provided, only the listed paths are checked
            out, reducing disk usage for large monorepos (T481).
        setup_command: Optional shell command to run *inside* the worktree
            after symlinking and copying.  Examples: ``"npm install"``,
            ``"uv sync"``, ``"make setup"``.
    """

    symlink_dirs: tuple[str, ...] = field(default_factory=tuple)
    copy_files: tuple[str, ...] = field(default_factory=tuple)
    sparse_paths: tuple[str, ...] = field(default_factory=tuple)
    setup_command: str | None = None


_STALE_LOCK_AGE_S = 300  # 5 minutes - locks older than this are considered stale


def _check_stale_lock(lock_path: Path, now: float) -> str | None:
    """Check a single lock file and remove it if stale.

    Args:
        lock_path: Path to the lock file.
        now: Current time (seconds since epoch).

    Returns:
        Warning message, or None if no issue.
    """
    if not lock_path.exists():
        return None
    try:
        age_s = now - lock_path.stat().st_mtime
        if age_s > _STALE_LOCK_AGE_S:
            lock_path.unlink()
            msg = f"Removed stale {lock_path.name} (age {age_s:.0f}s). Likely left by a crashed agent."
            logger.warning(msg)
            return msg
        msg = f"{lock_path} exists (age {age_s:.0f}s) - another git operation may be in progress"
        logger.info(msg)
        return msg
    except OSError as exc:
        msg = f"Could not inspect {lock_path}: {exc}"
        logger.warning(msg)
        return msg


def _check_git_health(repo_root: Path) -> list[str]:
    """Pre-flight health check for the git repository before worktree creation.

    Detects and auto-repairs common corruption left by crashed agents:
    1. Stale ``.git/index.lock`` - deleted if older than 5 minutes.
    2. Stale ``.git/worktrees/*/locked`` files - same treatment.
    3. Invalid HEAD - verified via ``git rev-parse --verify HEAD``.

    Args:
        repo_root: Absolute path to the repository root.

    Returns:
        List of human-readable warnings for issues that were detected
        (and, where possible, auto-repaired).  Empty list means healthy.
    """
    warnings: list[str] = []
    now = time.time()

    # 1. Check for stale .git/index.lock
    w = _check_stale_lock(repo_root / ".git" / "index.lock", now)
    if w:
        warnings.append(w)

    # 2. Check for stale .git/worktrees/*/locked files
    git_worktrees_dir = repo_root / ".git" / "worktrees"
    if git_worktrees_dir.is_dir():
        for wt_dir in git_worktrees_dir.iterdir():
            w = _check_stale_lock(wt_dir / "locked", now)
            if w:
                warnings.append(w)

    # 3. Verify HEAD is valid
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if result.returncode != 0:
            msg = f"git HEAD is invalid: {result.stderr.strip()}"
            logger.error(msg)
            warnings.append(msg)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        msg = f"Failed to verify git HEAD: {exc}"
        logger.error(msg)
        warnings.append(msg)

    return warnings


def _apply_sparse_checkout(worktree_path: Path, sparse_paths: Sequence[str]) -> bool:
    """Enable git sparse-checkout on a worktree.

    Args:
        worktree_path: Path to the worktree directory.
        sparse_paths: Paths to include in the sparse checkout.

    Returns:
        True if sparse checkout was applied successfully.
    """
    if not sparse_paths:
        return False
    try:
        result = subprocess.run(
            ["git", "sparse-checkout", "init", "--cone"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if result.returncode != 0:
            logger.warning("git sparse-checkout init failed: %s", result.stderr.strip())
            return False

        result = subprocess.run(
            ["git", "sparse-checkout", "set", *sparse_paths],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if result.returncode != 0:
            logger.warning("git sparse-checkout set failed: %s", result.stderr.strip())
            return False

        logger.info("Applied sparse checkout to worktree %s: %s", worktree_path, sparse_paths)
        return True
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        logger.warning("Sparse checkout failed for %s: %s", worktree_path, exc)
        return False


def _symlink_dirs(repo_root: Path, worktree_path: Path, dirs: Sequence[str]) -> None:
    """Symlink shared directories from repo root into the worktree.

    Args:
        repo_root: Repository root.
        worktree_path: Worktree directory.
        dirs: Directory names to symlink.
    """
    for dir_name in dirs:
        source = repo_root / dir_name
        target = worktree_path / dir_name
        if not source.exists():
            logger.debug("Skipping symlink for %r: source does not exist", dir_name)
            continue
        if target.exists() or target.is_symlink():
            logger.debug("Skipping symlink for %r: target already exists", dir_name)
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source)
            logger.info("Symlinked worktree/%s -> %s", dir_name, source)
        except OSError as exc:
            logger.warning("Failed to symlink %r into worktree: %s", dir_name, exc)


def _copy_files(repo_root: Path, worktree_path: Path, files: Sequence[str]) -> None:
    """Copy per-worktree files from repo root into the worktree.

    Args:
        repo_root: Repository root.
        worktree_path: Worktree directory.
        files: File names to copy.
    """
    for file_name in files:
        source = repo_root / file_name
        target = worktree_path / file_name
        if not source.is_file():
            logger.debug("Skipping copy of %r: source missing or not a file", file_name)
            continue
        if target.exists():
            logger.debug("Skipping copy of %r: target already exists", file_name)
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            record_own_file(worktree_path, target)
            logger.info("Copied %s into worktree", file_name)
        except OSError as exc:
            logger.warning("Failed to copy %r into worktree: %s", file_name, exc)


#: Characters that gitignore reads as pattern syntax rather than literal text.
#: A configured name is a path, never a pattern, so each one is escaped.
_GITIGNORE_GLOB_CHARS = frozenset("\\*?[")


def _escape_gitignore_path(rel: str) -> str:
    """Return *rel* as gitignore pattern text that matches exactly that path.

    A leading ``#`` or ``!`` needs no escape: every caller anchors the entry
    with ``/``, so neither is ever the first character of the line.
    """
    escaped = "".join(f"\\{ch}" if ch in _GITIGNORE_GLOB_CHARS else ch for ch in rel)
    # Trailing spaces are stripped by git unless escaped.
    stripped = escaped.rstrip(" ")
    return stripped + "\\ " * (len(escaped) - len(stripped))


def _copy_files_exclude_entries(repo_root: Path, files: Sequence[str]) -> tuple[str, ...]:
    """Build worktree-local exclude entries for the names in ``copy_files``.

    ``copy_files`` gives each worktree its own copy of untracked per-checkout
    inputs. Names in :data:`_MERGE_DENY_EXACT` (``.env`` and friends) are
    already excluded by :func:`_derive_local_exclude_entries`; any other name
    (``secrets.env``, ``config/local.toml``) was stageable, so an agent's
    ``git add -A`` committed it and the merge back failed with an
    untracked-overwrite error on a file nobody asked the agent to touch (#5966).

    Every configured name is included, not only the ones this run copied: a
    file already present at the target is skipped by :func:`_copy_files` and is
    just as stageable.

    Each entry is the name's resolved path relative to the repository root, in
    POSIX form, anchored with a leading ``/`` so it cannot hide a same-named
    file the project tracks elsewhere, and with gitignore metacharacters
    escaped so ``a[1].env`` matches that file and nothing else. Names that
    resolve outside the repository, or to a directory, are skipped:
    :func:`_copy_files` only copies files, and an anchored directory entry
    would hide every new file the agent writes under it.
    """
    root = repo_root.resolve()
    entries: list[str] = []
    for file_name in files:
        if not file_name.strip():
            continue
        candidate = (root / file_name).resolve()
        try:
            rel = candidate.relative_to(root)
        except ValueError:
            logger.warning("Not excluding copy_files entry %r: it resolves outside the repository", file_name)
            continue
        if not rel.parts or candidate.is_dir():
            continue
        entries.append("/" + _escape_gitignore_path(rel.as_posix()))
    return tuple(entries)


def setup_worktree_env(
    repo_root: Path,
    worktree_path: Path,
    config: WorktreeSetupConfig,
) -> None:
    """Set up the environment inside a newly-created worktree.

    1. Symlinks large shared directories so the agent doesn't need to
       reinstall dependencies.
    2. Copies per-worktree files (e.g. ``.env``) so each agent has its
       own editable copy. ``WorktreeManager.create`` excludes them, scoped to
       the worktree, before this runs (see :func:`_copy_files_exclude_entries`).
    3. Applies sparse checkout if configured.
    4. Optionally runs a setup command (e.g. ``npm install``) inside the
       worktree when symlinks are insufficient.

    Failures are logged as warnings but never propagate - a partially-set-up
    worktree is better than a hard spawn failure.

    Args:
        repo_root: Absolute path to the repository root.
        worktree_path: Path to the newly-created worktree directory.
        config: Environment setup configuration.
    """
    _symlink_dirs(repo_root, worktree_path, config.symlink_dirs)
    _copy_files(repo_root, worktree_path, config.copy_files)

    # --- Apply sparse checkout ------------------------------------------------
    if config.sparse_paths:
        if _apply_sparse_checkout(worktree_path, config.sparse_paths):
            logger.info("Sparse checkout applied to worktree: %s", config.sparse_paths)
        else:
            logger.warning("Sparse checkout failed for worktree %s", worktree_path)

    # --- Run optional setup command -------------------------------------------
    if config.setup_command:
        logger.info("Running worktree setup command: %s", config.setup_command)
        try:
            import shlex

            result = subprocess.run(
                shlex.split(config.setup_command),
                cwd=worktree_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_SETUP_COMMAND_TIMEOUT_S,
            )
            if result.returncode != 0:
                logger.warning(
                    "Worktree setup command exited %d: %s",
                    result.returncode,
                    result.stderr[:500],
                )
            else:
                logger.info("Worktree setup command succeeded")
        except subprocess.TimeoutExpired:
            logger.warning("Worktree setup command timed out after %ds", _SETUP_COMMAND_TIMEOUT_S)
        except OSError as exc:
            logger.warning("Failed to run worktree setup command: %s", exc)


def _derive_local_exclude_entries() -> tuple[str, ...]:
    """Build the local-exclude entry list from the merge guard's own deny list.

    Sourced directly from :data:`bernstein.core.git.git_pr._MERGE_DENY_PREFIXES`
    and :data:`bernstein.core.git.git_pr._MERGE_DENY_EXACT` rather than
    duplicated by hand, so the two can never drift apart: every path the
    merge-preflight guard would refuse is excluded here, at worktree-creation
    time, before it can ever be staged in the first place.

    ``/CLAUDE.md`` is added on top even though it is not in the guard's deny
    list: the orchestrator itself generates a session-specific ``CLAUDE.md``
    at the root of every worktree (see ``worktree_claude_md.write_claude_md``),
    so it is always a duplicate/decoy file at that path, never a genuine
    target-repo deliverable. Likewise ``/.claude/scheduled_tasks.json`` and
    ``/.claude/settings.local.json``: the spawner injects a per-session
    health-check cron task and Claude adapter settings at those paths (see
    ``spawner_core._inject_scheduled_tasks`` and ``adapters/claude.py``),
    which are orchestrator-authored runtime configuration rather than
    target-repo deliverables. All entries are anchored to the
    worktree root (leading ``/``) so they cannot shadow a same-named path a
    target project legitimately keeps elsewhere (e.g. a nested
    ``docs/CLAUDE.md`` or a ``.claude/`` skill/command the agent was tasked
    to author).
    """
    entries = [f"/{prefix}" for prefix in _MERGE_DENY_PREFIXES]
    entries.extend(f"/{exact}" for exact in sorted(_MERGE_DENY_EXACT))
    entries.append("/CLAUDE.md")
    entries.append("/.claude/scheduled_tasks.json")
    entries.append("/.claude/settings.local.json")
    return tuple(entries)


def _resolve_git_dir(worktree_path: Path) -> Path | None:
    """Resolve the *per-worktree* ``$GIT_DIR`` for *worktree_path*.

    This is deliberately the per-worktree dir (``.git/worktrees/<id>`` for a
    linked worktree), NOT the shared ``$GIT_COMMON_DIR``. ``.git/info/exclude``
    was tried first and rejected: it is not a per-worktree file - git always
    reads it from the *common* git dir shared by every worktree of a
    repository (confirmed empirically: writing to a linked worktree's own
    ``.git/worktrees/<id>/info/exclude`` has zero effect on that worktree's
    status - the common dir's copy is what applies, to *every* worktree of
    the clone, including the operator's own main checkout). That would
    silently change what an operator's own ``git add -A`` picks up in their
    main checkout - e.g. a freshly-created ``bernstein.yaml`` seed config
    would stop being staged with no warning, confirmed by reproduction. This
    resolves the per-worktree dir instead so the exclusion set via
    ``core.excludesFile`` below (see :func:`_ensure_worktree_local_excludes`)
    is scoped to this one worktree only.

    Returns ``None`` on any failure - the caller treats this as best-effort.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-dir"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_LOCAL_EXCLUDE_GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("Could not resolve git-dir for %s: %s", worktree_path, exc)
        return None
    if result.returncode != 0 or not isinstance(result.stdout, str) or not result.stdout.strip():
        logger.warning(
            "git rev-parse --git-dir failed for %s: %s",
            worktree_path,
            result.stderr.strip() if isinstance(result.stderr, str) else result.stderr,
        )
        return None
    git_dir = Path(result.stdout.strip())
    # ``--path-format=absolute`` guarantees an absolute path on success.
    # Refuse anything else rather than risk writing into a bogus
    # relative/CWD-derived location later.
    if not git_dir.is_absolute():
        logger.warning(
            "git rev-parse --git-dir returned a non-absolute path for %s: %r",
            worktree_path,
            str(git_dir),
        )
        return None
    return git_dir


def _run_git_config(worktree_path: Path, args: list[str]) -> bool:
    """Run ``git config <args>`` with ``cwd=worktree_path``. Best-effort.

    Returns ``True`` on a clean (returncode 0) run, ``False`` on any
    failure - logged, never raised.
    """
    try:
        result = subprocess.run(
            ["git", "config", *args],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_LOCAL_EXCLUDE_GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("git config %s failed for %s: %s", args, worktree_path, exc)
        return False
    if result.returncode != 0:
        logger.warning(
            "git config %s exited %d for %s: %s",
            args,
            result.returncode,
            worktree_path,
            result.stderr.strip() if isinstance(result.stderr, str) else result.stderr,
        )
        return False
    return True


_LOCAL_EXCLUDES_FILENAME = LOCAL_EXCLUDES_FILENAME

# Keys whose meaning changes the moment ``extensions.worktreeConfig`` is
# enabled. See :func:`_worktree_config_would_rescope_core_settings`.
_RESCOPED_BY_WORKTREE_CONFIG = ("core.worktree", "core.bare")

# Sentinel distinguishing "config could not be read" from "key is not set",
# so an unreadable config can fail closed instead of looking unset.
_CONFIG_READ_FAILED = "\x00config-read-failed"


def _read_shared_git_config(worktree_path: Path, key: str) -> str | None:
    """Read *key* from the shared (``--local``) repository config.

    ``--local`` is the config file shared by every worktree of the clone
    (``$GIT_COMMON_DIR/config``), which is the file whose semantics the
    ``extensions.worktreeConfig`` flag alters.

    Returns the value, ``None`` when the key is not set (git's documented
    exit code 1), or :data:`_CONFIG_READ_FAILED` on any other failure.
    """
    try:
        result = subprocess.run(
            ["git", "config", "--local", "--get", key],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_LOCAL_EXCLUDE_GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("Could not read %s for %s: %s", key, worktree_path, exc)
        return _CONFIG_READ_FAILED
    if result.returncode == 1:
        # Documented exit code for "key not present".
        return None
    if result.returncode != 0:
        logger.warning("git config --local --get %s exited %d for %s", key, result.returncode, worktree_path)
        return _CONFIG_READ_FAILED
    return result.stdout.strip()


def _worktree_config_would_rescope_core_settings(worktree_path: Path) -> bool:
    """Would enabling ``extensions.worktreeConfig`` re-scope this repo's config?

    With the extension off, ``core.worktree`` and ``core.bare`` in the shared
    repository config apply to the main worktree only. Enabling it removes
    that exception (git-worktree(1), CONFIGURATION FILE: "the exception for
    core.bare and core.worktree is gone"), so both immediately start applying
    to every *linked* worktree of the clone as well.

    Two ordinary setups keep those keys in the shared config:

    * a checkout that is itself a git submodule - its git-dir config always
      carries ``core.worktree`` pointing at the submodule's working dir
    * a bare repository that linked worktrees are added to (``core.bare =
      true``)

    In the first, flipping the extension redirects the agent's worktree onto
    the git dir itself, so ``git status`` reports the repository internals as
    untracked and the real tracked files as deleted. In the second, every
    linked worktree of the clone starts failing with "this operation must be
    run in a work tree". Both break worktrees bernstein does not own, and the
    flag is repository-wide and outlives the session.

    So bernstein declines to flip it there and runs without the exclusion -
    the same degradation as any other setup failure. Fails closed: an
    unreadable config counts as "would re-scope".
    """
    for key in _RESCOPED_BY_WORKTREE_CONFIG:
        value = _read_shared_git_config(worktree_path, key)
        if value is None:
            continue
        if value == _CONFIG_READ_FAILED:
            return True
        if key == "core.bare" and value.strip().lower() != "true":
            # ``core.bare = false`` is written by plain ``git init``/``clone``
            # and is harmless to re-scope: a linked worktree is not bare
            # either way.
            continue
        return True
    return False


def _ensure_worktree_local_excludes(worktree_path: Path, extra_entries: Sequence[str] = ()) -> None:
    """Scope orchestrator runtime-state exclusion to this worktree only.

    Bernstein orchestrates agents against arbitrary target repositories that
    have no reason to already ignore bernstein's own runtime state. Without
    this, an agent that follows its own "finish with ``git add -A && git
    commit``" instruction stages ``.sdd/*`` runtime state, ``attestations/``,
    ``auth/``, ``bernstein.yaml``, ``.env``, ``.claude/mcp.json``, and the
    orchestrator-generated ``CLAUDE.md`` - and the reap-and-merge preflight's
    forbidden-path guard then refuses the *entire* commit, diverting real
    work to the graveyard instead of merging it (or, for ``CLAUDE.md``,
    lets a decoy file merge silently since the guard does not forbid it).

    Mechanism: a bernstein-owned exclude file is written inside this
    worktree's own per-worktree git dir (never the tracked tree, so it is
    never staged, committed, or visible in the target repo's history), and
    wired up via ``git config --worktree core.excludesFile`` - which
    requires ``extensions.worktreeConfig`` (a one-time, idempotent,
    repository-local flag; itself never part of the tracked tree). This is
    the git-native way to scope a config value - and therefore an
    excludes file - to exactly one worktree. Verified empirically that a
    second, unconfigured worktree of the same clone and the operator's own
    main checkout are both completely unaffected: a freshly-created
    ``bernstein.yaml`` in either still stages normally via ``git add -A``.

    Best-effort throughout: any failure (old git without
    ``extensions.worktreeConfig`` support, a read-only git dir, ...) is
    logged and this worktree simply runs without the guard rather than
    risk leaking the exclusion scope beyond this one worktree.

    Args:
        worktree_path: Root of the newly-created worktree.
        extra_entries: Further exclude lines for this worktree only, such as
            the ``copy_files`` names from :func:`_copy_files_exclude_entries`.
    """
    git_dir = _resolve_git_dir(worktree_path)
    if git_dir is None:
        return

    if _worktree_config_would_rescope_core_settings(worktree_path):
        logger.warning(
            "Shared git config carries core.worktree or core.bare=true for %s; "
            "enabling extensions.worktreeConfig there would re-scope them onto every "
            "linked worktree of the clone. Skipping local excludes.",
            worktree_path,
        )
        return

    if not _run_git_config(worktree_path, ["extensions.worktreeConfig", "true"]):
        logger.warning("Could not enable extensions.worktreeConfig for %s; skipping local excludes", worktree_path)
        return

    exclude_path = git_dir / _LOCAL_EXCLUDES_FILENAME
    entries = (*_derive_local_exclude_entries(), *extra_entries)
    content = "\n".join(("# Local agent-orchestrator runtime state (not a project deliverable).", *entries, ""))
    try:
        exclude_path.write_text(content, encoding="utf-8")
    except OSError as exc:
        logger.warning("Failed to write local excludes to %s: %s", exclude_path, exc)
        return

    if not _run_git_config(worktree_path, ["--worktree", "core.excludesFile", str(exclude_path)]):
        logger.warning("Could not scope core.excludesFile to worktree %s", worktree_path)
        return

    logger.info("Configured worktree-scoped excludesFile for %s: %s (%s)", worktree_path, exclude_path, entries)


def _branch_exists(repo_root: Path, branch: str) -> bool:
    """Return True if *branch* resolves to a commit in *repo_root*."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", branch],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=_GRAVEYARD_GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False
    return result.returncode == 0


def _resolve_graveyard_base(repo_root: Path) -> str:
    """Resolve the default-branch ref used as the merge baseline for graveyard capture.

    A repository whose default branch is not ``main`` (``master``, ``trunk``,
    ...) would otherwise lose unmerged agent work, because ``git rev-list
    <branch> ^main`` fails when ``main`` does not exist and the failure was
    read as "nothing to preserve". Resolution order mirrors the project's
    canonical default-branch detection: ``origin/HEAD``, then the conventional
    names locally and as remote-tracking refs. Falls back to ``"main"`` only as
    a last resort.
    """
    try:
        head = subprocess.run(
            ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=_GRAVEYARD_GIT_TIMEOUT_S,
        )
        if head.returncode == 0:
            ref = head.stdout.strip()
            if ref.startswith("refs/remotes/origin/"):
                return ref.removeprefix("refs/remotes/origin/")
        for candidate in ("main", "master", "refs/remotes/origin/main", "refs/remotes/origin/master"):
            probe = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", candidate],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=_GRAVEYARD_GIT_TIMEOUT_S,
            )
            if probe.returncode == 0:
                return candidate
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return "main"


def _count_unmerged_commits(repo_root: Path, branch: str, base: str = "main") -> int:
    """Return how many commits on *branch* are not reachable from *base*.

    Uses ``git rev-list <branch> ^<base> --count``.

    Returns the real count, ``0`` when the branch is gone or genuinely fully
    merged, and ``-1`` when the branch still exists but the count could not be
    computed (for example the *base* ref does not exist). Callers treat any
    non-zero result, including ``-1``, as "preserve to the graveyard" so that
    unmerged work is never silently dropped on an inconclusive check.

    Args:
        repo_root: Repository root directory.
        branch: Branch name to compare against *base* (e.g. ``agent/<sid>``).
        base: Reference to compare against. Resolve it with
            :func:`_resolve_graveyard_base` so it matches the repo default
            branch rather than assuming ``main``.

    Returns:
        Number of commits on *branch* not in *base*; ``0`` when nothing is at
        risk; ``-1`` when the check was inconclusive but the branch exists.
    """
    try:
        git_args, git_env = agent_git(["rev-list", branch, f"^{base}", "--count"], repo_root)
        result = subprocess.run(
            ["git", *git_args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GRAVEYARD_GIT_TIMEOUT_S,
            **git_env,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.debug("rev-list for %s failed: %s", branch, exc)
        return -1 if _branch_exists(repo_root, branch) else 0
    if result.returncode != 0:
        logger.debug("rev-list for %s exited %d: %s", branch, result.returncode, result.stderr.strip())
        return -1 if _branch_exists(repo_root, branch) else 0
    raw = result.stdout.strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        logger.debug("rev-list for %s produced non-integer output: %r", branch, raw)
        return -1 if _branch_exists(repo_root, branch) else 0


def _count_orphan_commits(repo_root: Path, branch: str) -> int:
    """Return how many commits on *branch* are reachable from no other branch.

    These are the commits that ``git branch -D <branch>`` would orphan (make
    unreachable and gc-eligible). Computed as
    ``git rev-list <branch> --not --exclude=<branch> --branches --count`` so a
    branch whose work is already merged into ``main`` *or any other local
    branch* (the operator may run on a feature branch) reports ``0`` and is
    safe to delete without preservation - avoiding a false positive on the
    success path.

    Unlike :func:`_count_unmerged_commits` this does not assume a single
    ``main`` baseline, which is why it is used by :meth:`WorktreeManager.cleanup`
    (invoked on every branch delete, including successful merges) rather than
    only by the startup stale sweep.

    Returns the real count, ``0`` when the branch is gone or reachable
    elsewhere, and ``-1`` when the branch still exists but the count could not
    be computed. Callers treat any non-zero result, including ``-1``, as
    "preserve" so committed work is never silently dropped.

    Args:
        repo_root: Repository root directory.
        branch: Branch name to check (e.g. ``agent/<sid>``).

    Returns:
        Number of orphan commits; ``0`` when nothing is at risk; ``-1`` when
        the check was inconclusive but the branch exists.
    """
    try:
        git_args, git_env = agent_git(
            ["rev-list", branch, "--not", f"--exclude={branch}", "--branches", "--count"], repo_root
        )
        result = subprocess.run(
            ["git", *git_args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GRAVEYARD_GIT_TIMEOUT_S,
            **git_env,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.debug("orphan rev-list for %s failed: %s", branch, exc)
        return -1 if _branch_exists(repo_root, branch) else 0
    if result.returncode != 0:
        logger.debug("orphan rev-list for %s exited %d: %s", branch, result.returncode, result.stderr.strip())
        return -1 if _branch_exists(repo_root, branch) else 0
    raw = result.stdout.strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        logger.debug("orphan rev-list for %s produced non-integer output: %r", branch, raw)
        return -1 if _branch_exists(repo_root, branch) else 0


def _resolve_ref(repo_root: Path, ref: str) -> str | None:
    """Resolve *ref* to a SHA via ``git rev-parse``; return ``None`` on failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GRAVEYARD_GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.debug("rev-parse for %s failed: %s", ref, exc)
        return None
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def _graveyard_timestamp(now: float | None = None) -> str:
    """Return a filesystem- and ref-safe timestamp like ``20260418T103045Z``."""
    import datetime as _dt

    return _dt.datetime.fromtimestamp(now if now is not None else time.time(), tz=_dt.UTC).strftime("%Y%m%dT%H%M%SZ")


def _graveyard_ref_at(repo_root: Path, session_id: str, sha: str) -> str | None:
    """Return the newest graveyard ref of the session that points at *sha*, if any."""
    refs, _ = run_git_z(
        ["for-each-ref", "--sort=-version:refname", f"--points-at={sha}", "--format=%(refname)", _GRAVEYARD_REF_PREFIX],
        repo_root,
        timeout=_GRAVEYARD_GIT_TIMEOUT_S,
    )
    # A session name can begin with that of another one, so the rest has to be a time.
    ours = _re.compile(_re.escape(f"{_GRAVEYARD_REF_PREFIX}{session_id}-") + r"\d{8}T\d{6}Z(-\d+)?")
    return next((name for name in (refs[0].splitlines() if refs else ()) if ours.fullmatch(name)), None)


def _free_graveyard_ref(repo_root: Path, bundle_dir: Path, name: str) -> str:
    """Return a ref for *name* that nothing uses yet: a session can come by here twice in a second."""
    free, number = name, 1
    while _resolve_ref(repo_root, f"{_GRAVEYARD_REF_PREFIX}{free}") or (bundle_dir / f"{free}.bundle").exists():
        number += 1
        free = f"{name}-{number}"
    return f"{_GRAVEYARD_REF_PREFIX}{free}"


def preserve_branch_to_graveyard(
    repo_root: Path,
    session_id: str,
    *,
    branch: str | None = None,
    now: float | None = None,
) -> Path | None:
    """Move *branch* to ``refs/graveyard/<sid>-<ts>`` and export a bundle.

    Called before a destructive worktree cleanup when the session branch has
    unmerged commits.  The rescue path is:

    1. Resolve the current tip of ``agent/<sid>``.
    2. Create ``refs/graveyard/<sid>-<ts>`` pointing at that tip via
       ``git update-ref``.
    3. Emit a portable ``git bundle`` at
       ``.sdd/graveyard/<sid>-<ts>.bundle`` so the commits survive even if
       the repo's object database is later pruned.

    The original ``agent/<sid>`` branch is *not* deleted here - the caller
    (:meth:`WorktreeManager.cleanup`) already does that via ``git branch
    -D`` once the worktree has been removed.  Attempting to delete it
    earlier would fail because the branch is still checked out in the
    (stale) worktree; the graveyard ref already preserves the commits
    so deletion is safe at the later step.

    A worktree that has to stay comes by here on every start. When the
    graveyard already has the same commit of the session, nothing is added.

    On any failure the function logs a warning and returns ``None``. The ref can
    be there even so, when only the bundle failed. Before a caller deletes the
    branch, it has to check with :func:`_graveyard_ref_at`.

    Args:
        repo_root: Repository root directory.
        session_id: Agent session identifier.
        branch: Override branch name (defaults to ``agent/<session_id>``).
        now: Optional clock override (seconds since epoch) for deterministic
            tests.

    Returns:
        Path to the bundle file when the bundle was written, otherwise
        ``None`` (ref may still have been created - see logs).
    """
    source_branch = branch if branch is not None else f"agent/{session_id}"
    sha = _resolve_ref(repo_root, source_branch)
    if sha is None:
        logger.debug("Graveyard skip: branch %s does not resolve", source_branch)
        return None

    known = _graveyard_ref_at(repo_root, session_id, sha)
    bundle_dir = repo_root / _GRAVEYARD_DIR_REL
    ref_name = known or _free_graveyard_ref(repo_root, bundle_dir, f"{session_id}-{_graveyard_timestamp(now)}")
    bundle_path: Path | None = bundle_dir / f"{ref_name.removeprefix(_GRAVEYARD_REF_PREFIX)}.bundle"
    if known is not None and bundle_path.is_file():
        logger.debug("Graveyard skip: %s has %s already", known, sha[:12])
        return bundle_path

    # 1. Create the graveyard ref.
    try:
        update = subprocess.run(
            # With an empty old value git refuses to replace a ref that someone made meanwhile.
            ["git", "update-ref", ref_name, sha, sha if known else ""],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GRAVEYARD_GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("Graveyard update-ref failed for %s: %s", session_id, exc)
        return None
    if update.returncode != 0:
        logger.warning(
            "Graveyard update-ref for %s exited %d: %s",
            session_id,
            update.returncode,
            update.stderr.strip(),
        )
        return None

    # 2. Export a bundle so commits survive ``git gc``.
    bundle_dir.mkdir(parents=True, exist_ok=True)
    try:
        bundle = subprocess.run(
            ["git", "bundle", "create", str(bundle_path), ref_name],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GRAVEYARD_GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("Graveyard bundle create failed for %s: %s", session_id, exc)
        bundle_path = None
    else:
        if bundle.returncode != 0:
            logger.warning(
                "Graveyard bundle for %s exited %d: %s",
                session_id,
                bundle.returncode,
                bundle.stderr.strip(),
            )
            bundle_path = None

    logger.warning(
        "Preserved branch %s (sha=%s) to %s (bundle=%s)",
        source_branch,
        sha[:12],
        ref_name,
        bundle_path,
    )
    return bundle_path


def purge_graveyard(repo_root: Path, older_than_days: int = _GRAVEYARD_DEFAULT_PURGE_DAYS) -> int:
    """Remove graveyard refs and bundles older than *older_than_days*.

    Intended for operator-driven cleanup - never called automatically.  Both
    the ``refs/graveyard/*`` ref and the on-disk ``.sdd/graveyard/*.bundle``
    are purged independently so a partially-corrupted graveyard still shrinks.

    Args:
        repo_root: Repository root directory.
        older_than_days: Entries whose mtime (bundle) or committer date (ref)
            is older than this many days are purged.  Must be non-negative.

    Returns:
        Number of artifacts (refs + bundles) deleted.
    """
    if older_than_days < 0:
        raise ValueError(f"older_than_days must be >= 0, got {older_than_days}")

    cutoff = time.time() - (older_than_days * 86400)
    purged = 0

    # 1. Refs - list via for-each-ref with committer date.
    try:
        listing = subprocess.run(
            [
                "git",
                "for-each-ref",
                "--format=%(refname) %(committerdate:unix)",
                "refs/graveyard/",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GRAVEYARD_GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("purge_graveyard: for-each-ref failed: %s", exc)
        listing = None

    if listing is not None and listing.returncode == 0:
        for line in listing.stdout.splitlines():
            parts = line.strip().split(" ", 1)
            if len(parts) != 2:
                continue
            ref_name, ts_str = parts
            try:
                committed_at = float(ts_str)
            except ValueError:
                continue
            if committed_at > cutoff:
                continue
            try:
                delete = subprocess.run(
                    ["git", "update-ref", "-d", ref_name],
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=_GRAVEYARD_GIT_TIMEOUT_S,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
                logger.warning("purge_graveyard: update-ref -d %s failed: %s", ref_name, exc)
                continue
            if delete.returncode == 0:
                purged += 1
                logger.info("Purged graveyard ref %s", ref_name)
            else:
                logger.warning(
                    "purge_graveyard: update-ref -d %s exited %d: %s",
                    ref_name,
                    delete.returncode,
                    delete.stderr.strip(),
                )

    # 2. Bundles - plain filesystem walk; independent of git state.
    bundle_dir = repo_root / _GRAVEYARD_DIR_REL
    if bundle_dir.is_dir():
        for bundle in bundle_dir.iterdir():
            if not bundle.is_file() or bundle.suffix != ".bundle":
                continue
            try:
                mtime = bundle.stat().st_mtime
            except OSError:
                continue
            if mtime > cutoff:
                continue
            try:
                bundle.unlink()
            except OSError as exc:
                logger.warning("purge_graveyard: could not delete %s: %s", bundle, exc)
                continue
            purged += 1
            logger.info("Purged graveyard bundle %s", bundle)

    return purged


class WorktreeError(Exception):
    """Raised when a worktree operation fails irrecoverably."""


class WorktreeManager:
    """Manage per-session git worktrees for agent isolation.

    Each call to :meth:`create` produces an isolated checkout on a short-lived
    branch.  :meth:`cleanup` removes the worktree and branch.  The manager is
    intentionally thin - no state beyond the repo root; ground truth lives in
    ``git worktree list``.

    Args:
        repo_root: Absolute path to the repository root.
        setup_config: Optional environment setup applied after each worktree is
            created (symlinks, file copies, setup command).
        salvage_on_cleanup: Attempt to preserve runner logs, uncommitted
            work and unmerged commits during cleanup. Defaults to True.
        salvage_push: Let cleanup attempt to push a salvaged branch.
            Defaults to True and applies when cleanup salvages work.
    """

    def __init__(
        self,
        repo_root: Path,
        setup_config: WorktreeSetupConfig | None = None,
        *,
        salvage_on_cleanup: bool = True,
        salvage_push: bool = True,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self._base_dir = self.repo_root / _WORKTREE_BASE
        self._setup_config = setup_config
        self._salvage_on_cleanup = salvage_on_cleanup
        self._salvage_push = salvage_push
        self._shutdown_event: threading.Event | None = None
        self._last_salvage: SalvageResult | None = None

    def set_shutdown_event(self, shutdown_event: threading.Event | None) -> None:
        """Attach a shutdown event used to reject new worktree creation."""
        self._shutdown_event = shutdown_event

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _require_inside_base_dir(self, worktree_path: Path) -> None:
        """Raise unless *worktree_path* resolves to a direct child of the base dir.

        Raises:
            WorktreeError: If the resolved path is outside the base directory.
        """
        base = self._base_dir.resolve()
        resolved = worktree_path.resolve()
        if resolved.parent != base:
            raise WorktreeError(f"Worktree path '{worktree_path}' resolves outside the worktree base '{base}'")

    @contextmanager
    def _lock_slots(self, *session_ids: str) -> Iterator[None]:
        """Serialize manager mutations of a slot, including checkout and rollback."""
        # Case-insensitive filesystems can alias two spellings of the same slot.
        keys = {sha256(os.fsencode(session_id.casefold())).hexdigest() for session_id in session_ids}
        with ExitStack() as locks:
            try:
                for key in sorted(keys):
                    lock_path = self._base_dir / ".locks" / "mutation" / f"{key}.lock"
                    locks.enter_context(cross_process_lock(lock_path, timeout=60))
            except OSError as exc:
                raise WorktreeError(f"Could not lock worktree session(s) {', '.join(session_ids)}: {exc}") from exc
            yield

    def create(self, session_id: str) -> Path:
        """Create a git worktree for *session_id* and return its path.

        The worktree is created at ``.sdd/worktrees/{session_id}`` on branch
        ``agent/{session_id}``.  If either already exists, the method raises
        :class:`WorktreeError` so the caller can decide whether to reuse or
        fail the spawn.

        Args:
            session_id: Unique identifier for the agent session.

        Returns:
            Path to the newly-created worktree directory.

        Raises:
            WorktreeError: If *session_id* is not a valid worktree slug, if
                the resulting path would fall outside the worktree base
                directory, if the worktree or branch already exists, or if
                the ``git worktree add`` command fails for any other reason.
        """
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            raise WorktreeError("Orchestrator shutting down - refusing new worktree")

        # The id becomes a directory name and part of a branch name: validate
        # it as a slug, then confirm the resolved path stays under the base
        # directory (a symlink planted at the target would otherwise redirect
        # the worktree) before anything touches the filesystem.
        validate_worktree_slug(session_id)
        worktree_path = self._base_dir / session_id
        branch_name = f"agent/{session_id}"
        with self._lock_slots(session_id):
            self._require_inside_base_dir(worktree_path)
            self._add_checkout(session_id, worktree_path, branch_name)
            self._finish_create(session_id, worktree_path, branch_name)
        return worktree_path

    def _finish_create(self, session_id: str, worktree_path: Path, branch_name: str) -> None:
        # The worktree and agent branch now exist.  Every remaining step runs
        # inside an undo handler so that a failure - including a cancellation
        # delivered mid-setup, which is a BaseException rather than an
        # Exception - cannot leave the worktree or the agent branch behind.
        # The cleanup is bounded git plumbing, so a plain handler is enough:
        # no ``asyncio.shield`` (shielding an unbounded cleanup would turn a
        # cancel into a hang).
        try:
            # Ensure runtime/agent-control state is excluded, scoped to
            # THIS worktree only, before the agent ever runs ``git add -A``
            # (#3017). Never touches the tracked tree, so nothing here is
            # staged, committed, or visible in the target repo's history -
            # and never touches the shared git dir either, so it cannot
            # change what the operator's own main checkout (or any other
            # worktree of the same clone) picks up. Must happen before any
            # setup step that might itself write into the worktree.
            copy_entries: tuple[str, ...] = ()
            if self._setup_config is not None:
                copy_entries = _copy_files_exclude_entries(self.repo_root, self._setup_config.copy_files)
            mark_as_ours(worktree_path)
            _ensure_worktree_local_excludes(worktree_path, copy_entries)

            # Write lock file for stale detection (T487)
            worker_pid = os.getpid()
            write_worktree_lock(self.repo_root, session_id, pid=worker_pid)

            allowed_symlinks: tuple[str, ...] = ()
            if self._setup_config is not None:
                setup_worktree_env(self.repo_root, worktree_path, self._setup_config)
                allowed_symlinks = self._setup_config.symlink_dirs

            isolation_result = validate_worktree_isolation(
                worktree_path,
                self.repo_root,
                allowed_symlink_dirs=allowed_symlinks,
            )
            if not isolation_result.passed:
                raise WorktreeError(
                    f"Worktree isolation violated for session '{session_id}': " + "; ".join(isolation_result.violations)
                )
        except BaseException:
            self._undo_partial_create(session_id, worktree_path, branch_name)
            raise

        logger.info("Created worktree %s (branch %s)", worktree_path, branch_name)

    def _add_checkout(self, session_id: str, worktree_path: Path, branch_name: str) -> None:
        """Run git worktree add with the session slot lock held."""
        if worktree_path.exists():
            raise WorktreeError(f"Worktree path '{worktree_path}' already exists")

        for warning in _check_git_health(self.repo_root):
            logger.warning("Git health pre-check: %s", warning)

        try:
            result = worktree_add(self.repo_root, worktree_path, branch_name)
        except BaseException:
            self._undo_failed_checkout(session_id, worktree_path, branch_name)
            raise
        if result.ok:
            return

        if self._undo_failed_checkout(session_id, worktree_path, branch_name):
            raise WorktreeError(f"git worktree add failed for session '{session_id}': {result.stderr.strip()}")
        stderr = result.stderr.strip()
        if "already exists" in stderr:
            raise WorktreeError(
                f"Branch '{branch_name}' already exists. Delete it manually or call cleanup() first. Git: {stderr}"
            )
        raise WorktreeError(f"git worktree add failed for session '{session_id}': {stderr}")

    def _undo_failed_checkout(self, session_id: str, worktree_path: Path, branch_name: str) -> bool:
        """Roll back a checkout that Git registered before reporting failure."""
        try:
            if not self.owns(worktree_path):
                return False
            head = run_git(["symbolic-ref", "--quiet", "HEAD"], worktree_path, timeout=10)
            if not head.ok or head.stdout.strip() != f"refs/heads/{branch_name}":
                return False
        except Exception as exc:
            logger.warning("Could not identify the failed checkout for %s: %s", session_id, exc)
            return False
        self._undo_partial_create(session_id, worktree_path, branch_name)
        return True

    def _undo_partial_create(self, session_id: str, worktree_path: Path, branch_name: str) -> None:
        """Undo a partially-created worktree after checkout or setup fails.

        Removes the worktree and deletes the agent branch so ``create`` never
        leaves either behind.  Deliberately does *not* run the salvage path
        used by :meth:`cleanup`: at this point no agent has run in the
        worktree, there is nothing to salvage, and salvage would rename the
        agent branch to ``salvage/<id>`` - leaving a ref behind and defeating
        the "back to prior state" guarantee.

        Best-effort and never raises, so the caller re-raises the original
        error verbatim rather than masking it with a cleanup failure.
        """
        try:
            worktree_remove(self.repo_root, worktree_path)
        except Exception as exc:
            logger.warning("undo create: worktree remove failed for %s: %s", session_id, exc)
        try:
            branch_delete(self.repo_root, branch_name)
        except Exception as exc:
            logger.warning("undo create: branch delete failed for %s: %s", session_id, exc)
        try:
            remove_worktree_lock(self.repo_root, session_id)
        except Exception as exc:
            logger.warning("undo create: lock removal failed for %s: %s", session_id, exc)

    def owns(self, worktree_path: Path) -> bool:
        """Return whether *worktree_path* is a linked worktree in this manager's slot directory.

        A linked worktree carries a ``.git`` *file* pointing at the shared git
        dir; a plain directory under the base does not, and is not one of the
        session worktrees :meth:`create` makes.
        """
        return worktree_path.resolve().parent == self._base_dir.resolve() and (worktree_path / ".git").is_file()

    def adopt(self, worktree_path: Path, session_id: str) -> Path:
        """Hand an existing session worktree to *session_id* and return its new path.

        A resumed agent (crash recovery, gate repair) continues in the
        worktree of the agent it replaces, but the merge, the merge gates and
        :meth:`cleanup` all find a session's work as
        ``.sdd/worktrees/{session_id}`` on ``agent/{session_id}``. Left under
        the old name, the resumed work would be gated against the repository
        root and merged from a branch that does not exist. Moving the
        worktree and renaming its branch keeps that one naming rule true for
        the new session; uncommitted files move with the worktree, and the
        lock follows. Adopting back under the original name undoes it.

        Args:
            worktree_path: A worktree of this manager (``.sdd/worktrees/<id>``).
            session_id: The session taking it over.

        Returns:
            The worktree's path under *session_id*; *worktree_path* itself
            when it already carries that name.

        Raises:
            WorktreeError: If *session_id* is not a valid slug, either path
                falls outside the base directory, the target already
                exists, or a git step fails. A failed branch rename moves
                the worktree back before raising.
        """
        validate_worktree_slug(session_id)
        old_id = worktree_path.name
        with self._lock_slots(old_id, session_id):
            self._require_inside_base_dir(worktree_path)
            return self._adopt_locked(worktree_path, old_id, session_id)

    def _adopt_locked(self, worktree_path: Path, old_id: str, session_id: str) -> Path:
        if old_id == session_id:
            return worktree_path
        target = self._base_dir / session_id
        self._require_inside_base_dir(target)
        if target.exists():
            raise WorktreeError(f"Cannot adopt worktree '{worktree_path}': '{target}' already exists")

        old_branch = f"agent/{old_id}"
        new_branch = f"agent/{session_id}"
        try:
            moved = run_git(["worktree", "move", str(worktree_path), str(target)], self.repo_root, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorktreeError(f"git worktree move failed for '{worktree_path}': {exc}") from exc
        if not moved.ok:
            raise WorktreeError(f"git worktree move failed for '{worktree_path}': {moved.stderr.strip()}")
        try:
            renamed = run_git(["branch", "-m", old_branch, new_branch], self.repo_root, timeout=30)
            rename_error = renamed.stderr.strip() if not renamed.ok else ""
        except (OSError, subprocess.SubprocessError) as exc:
            rename_error = str(exc)
        if rename_error:
            try:
                undo = run_git(["worktree", "move", str(target), str(worktree_path)], self.repo_root, timeout=30)
                if not undo.ok:
                    logger.error("adopt: could not move %s back to %s: %s", target, worktree_path, undo.stderr.strip())
            except (OSError, subprocess.SubprocessError) as exc:
                logger.error("adopt: could not move %s back to %s: %s", target, worktree_path, exc)
            raise WorktreeError(f"git branch -m {old_branch} {new_branch} failed: {rename_error}")

        remove_worktree_lock(self.repo_root, old_id)
        write_worktree_lock(self.repo_root, session_id, pid=os.getpid())
        logger.info("Adopted worktree %s as %s (branch %s)", worktree_path, target, new_branch)
        return target

    def cleanup(self, session_id: str) -> None:
        """Remove the worktree and branch for *session_id*.

        Best-effort: logs warnings for individual failures but does not raise.
        Safe to call even if the worktree was never created or already cleaned.

        Before the destructive ``git worktree remove --force`` call, the
        session's runner logs are copied to ``.sdd/runtime/agent_logs/<id>/``
        and any uncommitted work in the worktree is salvaged via
        :func:`~bernstein.core.git.salvage.salvage_worktree` so the diff is
        recoverable post-cleanup. When that fails, the worktree stays.

        Args:
            session_id: The session whose worktree should be removed.
        """
        self._last_salvage = None
        try:
            with self._lock_slots(session_id):
                self._cleanup_locked(session_id)
        except WorktreeError as exc:
            logger.warning("Could not clean up worktree for %s: %s", session_id, exc)

    def _cleanup_locked(self, session_id: str) -> None:
        worktree_path = self._base_dir / session_id
        branch_name = f"agent/{session_id}"

        # 1. Keep the runner logs, salvage uncommitted work and remove the
        #    worktree. The logs are copied here, not only by the callers, so that
        #    no path to cleanup can forget them.
        if self._salvage_on_cleanup and os.path.lexists(worktree_path):

            def _delete() -> bool:
                self._force_remove(session_id, worktree_path)
                return True  # What is left on failure is handled below.

            outcome = remove_worktree(self.repo_root, worktree_path, session_id, _delete)
            self._last_salvage = outcome.saved
            if not outcome.removed:
                self._push_salvaged(session_id)
                return
        elif (worktree_path / ".git").is_file() and not made_by_us(worktree_path, session_id):
            logger.warning("Keeping %s: Bernstein did not make this worktree", worktree_path)
            return
        else:
            self._force_remove(session_id, worktree_path)

        # 1b. Windows: git can leave the directory behind when a file inside
        # it is still locked (antivirus, indexers, a slow-to-exit child
        # holding a handle) or read-only.  Retry the removal with the
        # platform-layer helper (read-only clearing + backoff), then prune
        # the now-orphaned worktree metadata.  POSIX behaviour is unchanged.
        if IS_WINDOWS and worktree_path.exists():
            if robust_rmtree(worktree_path):
                prune_worktrees(self.repo_root)
            else:
                logger.warning(
                    "Residual worktree directory could not be removed for %s: %s",
                    session_id,
                    worktree_path,
                )

        self._push_salvaged(session_id)

        # 1c. Preserve committed-but-unmerged work to the graveyard before the
        #     force branch delete (issue #2792). The step-0 salvage only
        #     captures *uncommitted* state, so a worker that committed its work
        #     and then had its merge-back fail would otherwise lose that commit
        #     to ``git branch -D``. When the branch still exists and holds
        #     commits reachable from no other branch, rescue them to
        #     ``refs/graveyard/<sid>-<ts>`` + a bundle. Gated on the same flag
        #     as the uncommitted salvage; a merged branch (the success path)
        #     reports zero orphan commits and is deleted as before. When the
        #     rescue fails, the branch is the only name those commits have, so
        #     it stays.
        keep_branch = False
        if self._salvage_on_cleanup:
            try:
                orphan = _count_orphan_commits(self.repo_root, branch_name)
                if orphan != 0:
                    logger.warning(
                        "Branch %s has %s committed-but-unmerged commit(s); preserving to graveyard before delete",
                        branch_name,
                        orphan if orphan > 0 else "an unknown number of",
                    )
                    preserve_branch_to_graveyard(self.repo_root, session_id, branch=branch_name)
                    tip = _resolve_ref(self.repo_root, f"refs/heads/{branch_name}")
                    keep_branch = tip is None or _graveyard_ref_at(self.repo_root, session_id, tip) is None
            except Exception as exc:  # defensive - never let preservation block cleanup
                keep_branch = True
                logger.warning(
                    "Committed-work graveyard preservation crashed for %s (continuing cleanup): %s",
                    session_id,
                    exc,
                )

        # 2. Delete the branch
        #    When salvage moved the branch to salvage/<id> the original agent
        #    branch no longer exists; branch_delete will report "not found"
        #    which we already swallow below.
        try:
            if keep_branch:
                logger.warning("Keeping branch %s: its commits could not be saved elsewhere", branch_name)
            else:
                result = branch_delete(self.repo_root, branch_name)
                if not result.ok and "not found" not in result.stderr:
                    logger.warning(
                        "git branch -D failed for %s: %s",
                        branch_name,
                        result.stderr.strip(),
                    )
        except Exception as exc:
            logger.warning("Failed to delete branch %s: %s", branch_name, exc)

        # 3. Remove lock file
        remove_worktree_lock(self.repo_root, session_id)

        logger.info("Cleaned up worktree for session %s", session_id)

    def _force_remove(self, session_id: str, worktree_path: Path) -> None:
        """Remove the worktree with everything in it. Logs a failure and does not raise."""
        try:
            result = worktree_remove(self.repo_root, worktree_path)
            if "not a working tree" in result.stderr:
                # An orphan that git does not list. Its content has been moved out.
                if self._salvage_on_cleanup and worktree_path.is_dir():
                    robust_rmtree(worktree_path)
            elif not result.ok:
                logger.warning("git worktree remove failed for %s: %s", session_id, result.stderr.strip())
        except Exception as exc:
            logger.warning("Failed to remove worktree for %s: %s", session_id, exc)

    def _push_salvaged(self, session_id: str) -> None:
        """Push the salvage branch of the last cleanup step, when there is one and pushing is on."""
        saved = self._last_salvage
        if not self._salvage_push or saved is None or saved.branch is None:
            return
        pushed, errors = push_salvage_branch(self.repo_root, saved.branch, session_id)
        self._last_salvage = replace(saved, branch_pushed=pushed, errors=[*saved.errors, *errors])

    @property
    def last_salvage(self) -> SalvageResult | None:
        """Return the salvage result from the most recent cleanup call.

        ``None`` if no cleanup has been invoked yet or salvage was disabled.
        Useful for tests and for operators who want to log/emit metrics on
        the salvage outcome.
        """
        return self._last_salvage

    def cleanup_all_stale(self) -> int:
        """Remove all worktrees under the base dir from prior runs.

        Called at startup to ensure stale worktrees don't block new spawns.

        Uses both PID-file and lock-file stale detection. Active worktrees
        (live process or valid lock) are never removed.

        Any stale session whose ``agent/<sid>`` branch has commits not yet
        reachable from ``main`` is preserved to
        ``refs/graveyard/<sid>-<ts>`` with an accompanying bundle at
        ``.sdd/graveyard/<sid>-<ts>.bundle`` *before* the destructive
        cleanup runs. This prevents ``kill -9`` / OOM of a
        prior orchestrator from silently wiping unmerged agent work on
        the next startup.

        Returns:
            Number of worktrees cleaned up.
        """
        prune_worktrees(self.repo_root)

        cleaned = 0
        for entry in worktree_directories(self._base_dir):
            try:
                with self._lock_slots(entry.name):
                    if entry.is_dir() and self._cleanup_if_stale_locked(entry.name):
                        cleaned += 1
            except WorktreeError as exc:
                logger.warning("Could not clean up stale worktree for %s: %s", entry.name, exc)
        return cleaned

    def _cleanup_if_stale_locked(self, session_id: str) -> bool:
        if self._is_session_live(session_id):
            logger.debug("Keeping live worktree %s during stale cleanup", session_id)
            return False

        worktree_path = self._base_dir / session_id
        # Preserve unmerged commits to the graveyard before we nuke
        # the branch. A crashed agent may have committed
        # work locally that never reached main; ``git worktree
        # remove --force`` followed by ``git branch -D`` would make
        # those commits unreachable and gc-eligible.
        branch_name = f"agent/{session_id}"
        base_ref = _resolve_graveyard_base(self.repo_root)
        try:
            unmerged = _count_unmerged_commits(self.repo_root, branch_name, base=base_ref)
        except Exception as exc:  # defensive - preserve rather than drop work
            logger.debug("Graveyard pre-check failed for %s: %s", session_id, exc)
            unmerged = -1 if _branch_exists(self.repo_root, branch_name) else 0
        # Any non-zero result preserves: >0 is a real count, -1 means the
        # check was inconclusive but the branch exists, so we keep the work.
        if unmerged != 0:
            logger.warning(
                "Stale worktree %s has %s unmerged commit(s) (base %s); preserving to graveyard",
                session_id,
                unmerged if unmerged > 0 else "an unknown number of",
                base_ref,
            )
            try:
                preserve_branch_to_graveyard(self.repo_root, session_id, branch=branch_name)
            except Exception as exc:  # defensive - log and proceed
                logger.warning(
                    "Graveyard preservation crashed for %s (continuing cleanup): %s",
                    session_id,
                    exc,
                )

        logger.info("Cleaning stale worktree: %s", session_id)
        self._last_salvage = None
        self._cleanup_locked(session_id)
        return not worktree_path.exists()

    def _is_session_live(self, session_id: str) -> bool:
        """Return True if the session still has a live process or lock."""
        pid_alive = self._session_has_live_pid(session_id)
        lock_not_stale = not is_worktree_lock_stale(self.repo_root, session_id)
        return pid_alive or lock_not_stale

    def is_held_by_another_process(self, session_id: str) -> bool:
        """Return True when a live worker, or another live orchestrator, uses the worktree.

        See :func:`session_in_use`.
        """
        return session_in_use(self.repo_root, session_id, ignore_own_lock=True)

    def _session_has_live_pid(self, session_id: str) -> bool:
        """Return True when the session has a live recorded worker process."""
        return _live_pid(self.repo_root / ".sdd" / "runtime" / "pids" / f"{session_id}.json", "worker_pid") != 0

    def list_active(self) -> list[str]:
        """Return session IDs that currently have active worktrees.

        Queries ``git worktree list`` and filters for paths under
        ``.sdd/worktrees/``.  Only the directory name (== session_id) is
        returned.

        Returns:
            List of active session IDs (may be empty).
        """
        try:
            output = worktree_list(self.repo_root)
        except Exception as exc:
            logger.warning("git worktree list failed: %s", exc)
            return []

        session_ids: list[str] = []

        for line in output.splitlines():
            if not line.startswith("worktree "):
                continue
            wt_path = line[len("worktree ") :].strip()
            # Containment, not a prefix. ``cleanup`` can only ever act on
            # ``self._base_dir / session_id``, one level down, so a worktree
            # at any other depth is by construction not one this manager
            # owns. A prefix test admits three things this does not:
            #
            # * a sibling - ``.sdd/worktrees-archive/s1`` starts with
            #   ``.sdd/worktrees``;
            # * a nested path - ``.sdd/worktrees/session-1/vendor`` yields
            #   ``vendor``, an id that does not round-trip;
            # * nothing at all on Windows, where ``git worktree list``
            #   emits forward slashes and a locally built prefix does not.
            #
            # None of those stays in a listing. ``bernstein cleanup`` feeds
            # this straight into ``cleanup(session_id)``, which removes
            # ``.sdd/worktrees/<id>`` *and* deletes branch ``agent/<id>`` -
            # so a harvested name can delete a branch that does exist even
            # when the worktree it names does not.
            #
            # Comparing paths rather than strings also makes the ``.name``
            # below provably the session id: once the parent is the base, the
            # name is what ``cleanup`` joins back on.
            if same_directory(Path(wt_path).parent, self._base_dir):
                session_ids.append(Path(wt_path).name)

        return session_ids


# ---------------------------------------------------------------------------
# Slug validation for worktree names (T572)
# ---------------------------------------------------------------------------

_SLUG_MAX_LEN = 64
_SLUG_PATTERN = _re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}[a-zA-Z0-9]$|^[a-zA-Z0-9]$")
_SLUG_RESERVED = frozenset({".", "..", "HEAD", "FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD"})


def validate_worktree_slug(slug: str) -> str:
    """Validate and return *slug* for use as a worktree session identifier (T572).

    Rules:
    - 1-64 characters.
    - Starts and ends with alphanumeric.
    - Interior characters: alphanumeric, ``-``, ``_``, ``.``.
    - No path traversal (``..``, ``/``, ``\\``).
    - Not a reserved git name.

    Args:
        slug: Candidate session identifier.

    Returns:
        The validated slug (unchanged).

    Raises:
        WorktreeError: If the slug is invalid.
    """
    if not slug:
        raise WorktreeError("Worktree slug must not be empty")
    if len(slug) > _SLUG_MAX_LEN:
        raise WorktreeError(f"Worktree slug too long ({len(slug)} chars, max {_SLUG_MAX_LEN}): {slug!r}")
    if "/" in slug or "\\" in slug:
        raise WorktreeError(f"Worktree slug must not contain path separators: {slug!r}")
    if ".." in slug:
        raise WorktreeError(f"Worktree slug must not contain '..': {slug!r}")
    if slug in _SLUG_RESERVED:
        raise WorktreeError(f"Worktree slug is a reserved git name: {slug!r}")
    if not _SLUG_PATTERN.match(slug):
        raise WorktreeError(f"Worktree slug contains invalid characters (allowed: a-z A-Z 0-9 - _ .): {slug!r}")
    return slug


# ---------------------------------------------------------------------------
# Worktree lock file protocol (T580)
# ---------------------------------------------------------------------------

_WORKTREE_LOCK_DIR = ".sdd/worktrees/.locks"


def write_worktree_lock(repo_root: Path, session_id: str, pid: int) -> Path:
    """Write a PID-based lock file for an active worktree (T580).

    Args:
        repo_root: Repository root directory.
        session_id: Agent session identifier.
        pid: Worker process PID.

    Returns:
        Path to the written lock file.
    """
    lock_dir = repo_root / _WORKTREE_LOCK_DIR
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{session_id}.lock"
    payload = {
        "session_id": session_id,
        "pid": pid,
        "created_at": time.time(),
    }
    lock_path.write_text(json.dumps(payload), encoding="utf-8")
    return lock_path


def remove_worktree_lock(repo_root: Path, session_id: str) -> None:
    """Remove the lock file for a worktree session (T580), unless the repository tracks it.

    Args:
        repo_root: Repository root directory.
        session_id: Agent session identifier.
    """
    lock_path = repo_root / _WORKTREE_LOCK_DIR / f"{session_id}.lock"
    if not os.path.lexists(lock_path):
        return
    tracked = tracked_files(repo_root)
    if tracked is None or tracked.overlaps(lock_path):
        logger.debug("Leaving %s: the repository tracks it, or git could not tell", lock_path)
        return
    try:
        lock_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Failed to remove worktree lock for %s: %s", session_id, exc)


def is_worktree_lock_stale(repo_root: Path, session_id: str) -> bool:
    """Return True if the worktree lock is stale (process no longer alive) (T580).

    Args:
        repo_root: Repository root directory.
        session_id: Agent session identifier.

    Returns:
        True if the lock file is absent or the recorded PID is dead. A lock
        that cannot be read is not stale.
    """
    return _live_pid(repo_root / _WORKTREE_LOCK_DIR / f"{session_id}.lock", "pid") == 0


def session_in_use(repo_root: Path, session_id: str, *, ignore_own_lock: bool = False) -> bool:
    """Return True when a live worker or a live orchestrator uses the worktree of *session_id*.

    Args:
        repo_root: Repository root directory.
        session_id: Agent session identifier.
        ignore_own_lock: Do not count a lock of this process. It writes its PID
            into the lock of every worktree it creates, so for a caller that
            knows its active sessions the lock says nothing more.
    """
    if _live_pid(repo_root / ".sdd" / "runtime" / "pids" / f"{session_id}.json", "worker_pid"):
        return True
    holder = _live_pid(repo_root / _WORKTREE_LOCK_DIR / f"{session_id}.lock", "pid")
    return holder != 0 and not (ignore_own_lock and holder == os.getpid())


def _live_pid(path: Path, key: str) -> int:
    """Return the PID that the JSON file at *path* names under *key* when that process runs.

    0 when there is no such process, -1 when the file is there and cannot be
    read: then nobody can tell.
    """
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return 0
        data = json.loads(path.read_text(encoding="utf-8"))
        pid = int(data.get(key) or 0) if isinstance(data, dict) else 0
    except (FileNotFoundError, NotADirectoryError, OverflowError, TypeError, ValueError):
        return 0
    except OSError as exc:
        logger.debug("Could not read %s: %s", path, exc)
        return -1
    return pid if pid > 0 and process_alive(pid) else 0


# ---------------------------------------------------------------------------
# Sparse checkout for agent worktrees (T573)
# ---------------------------------------------------------------------------


def apply_sparse_checkout(
    worktree_path: Path,
    sparse_paths: list[str],
    *,
    timeout: int = 30,
) -> bool:
    """Apply sparse checkout to a worktree (T573).

    Enables ``git sparse-checkout`` in cone mode and sets the given paths.
    Falls back gracefully if the git version does not support sparse checkout.

    Args:
        worktree_path: Path to the worktree directory.
        sparse_paths: List of paths/patterns to include in the sparse checkout.
        timeout: Command timeout in seconds.

    Returns:
        True if sparse checkout was applied, False if unsupported or skipped.
    """
    if not sparse_paths:
        return False

    try:
        # Enable sparse checkout
        result = subprocess.run(
            ["git", "sparse-checkout", "init", "--cone"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if result.returncode != 0:
            logger.warning(
                "git sparse-checkout init failed for %s: %s",
                worktree_path,
                result.stderr.strip(),
            )
            return False

        # Set the paths
        result = subprocess.run(
            ["git", "sparse-checkout", "set", *sparse_paths],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if result.returncode != 0:
            logger.warning(
                "git sparse-checkout set failed for %s: %s",
                worktree_path,
                result.stderr.strip(),
            )
            return False

        logger.info("Applied sparse checkout to %s: %s", worktree_path, sparse_paths)
        return True

    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        logger.warning("Sparse checkout failed for %s: %s", worktree_path, exc)
        return False
