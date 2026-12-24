"""Incremental merge support for long-running agents.

Allows an agent to merge a subset of its completed files into the main branch
*before* the full task finishes.  A test-writing agent can push the first five
test files while still writing the remaining five, reducing wall-clock time.

Public API
----------
- :func:`incremental_merge_files` - merge specific committed files from an
  agent's branch into the current branch of the main repo.
- :func:`get_incremental_merge_state` - read which files have already been
  merged for a given session.
- :class:`IncrementalMergeResult` - result of a single partial merge.
- :class:`IncrementalMergeState` - cumulative state across all partial merges
  for one agent session.

Design notes
------------
The merge is performed by running ``git checkout agent/<session_id> -- <files>``
in the *main* repo (not the worktree).  This copies the exact file contents
from the agent's branch without triggering a full merge commit.  A follow-up
``git commit`` records the snapshot with a descriptive message.

Files that have not been committed to the agent's branch yet are returned as
``uncommitted_files`` and skipped - the agent must commit them in its worktree
first.  Already-merged files (recorded in the state file) are also skipped to
prevent double-merging.

State persistence
-----------------
Merge state is written to ``.sdd/runtime/incremental_merges/<session_id>.json``
so it survives server restarts and can be consulted at final-merge time to
avoid re-applying already-merged changes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import posixpath
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from bernstein.core.git.git_basic import GitResult, operation_in_progress, run_git, run_git_z
from bernstein.core.git.read_set_admission import ReadSetAdmissionRefused, check_read_set_changed
from bernstein.core.git.read_set_receipt import refuse_read_set
from bernstein.core.git.salvage import hidden_edits
from bernstein.core.quality.run_config_gate import check_paths

if TYPE_CHECKING:
    from bernstein.core.security.audit_chain import AuditChainStore

logger = logging.getLogger(__name__)

# One lock per session prevents concurrent partial-merge calls for the same
# session from racing each other.  A global lock would unnecessarily serialise
# merges from different sessions.
_SESSION_LOCKS: dict[str, threading.Lock] = {}
_SESSION_LOCKS_GUARD = threading.Lock()

_STATE_DIR_NAME = "incremental_merges"


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class IncrementalMergeResult:
    """Result of a single :func:`incremental_merge_files` call.

    Attributes:
        success: True when at least one file was merged and committed.
        merged_files: Files successfully written to the main branch.
        skipped_already_merged: Files that were already merged in a prior
            partial-merge call (skipped to avoid double-applying).
        uncommitted_files: Files the agent has not yet committed to its branch
            (skipped - caller must commit them in the worktree first).
        conflicting_files: Files whose content conflicted during checkout.
        dirty_files: Files the operator has modified in the main workdir
            (staged or unstaged) and that would be clobbered by the merge.
            When non-empty, the merge aborts without touching the working tree.
        commit_sha: SHA of the incremental commit, or empty string if nothing
            was committed (e.g. all files skipped).
        error: Human-readable error message on failure, empty on success.
    """

    success: bool
    merged_files: list[str]
    skipped_already_merged: list[str]
    uncommitted_files: list[str]
    conflicting_files: list[str]
    commit_sha: str
    error: str
    dirty_files: list[str] = field(default_factory=list)


@dataclass
class IncrementalMergeState:
    """Cumulative partial-merge history for one agent session.

    Attributes:
        session_id: The agent session this state belongs to.
        merged_files: All files that have been incrementally merged so far
            (union across all partial-merge calls).
        merge_commits: Git SHAs of the incremental merge commits, in order.
        last_merged_ts: Unix timestamp of the most recent partial merge.
    """

    session_id: str
    merged_files: list[str] = field(default_factory=list)
    merge_commits: list[str] = field(default_factory=list)
    last_merged_ts: float = 0.0

    def to_dict(self) -> dict[str, object]:
        """Serialise to a JSON-friendly dict."""
        return {
            "session_id": self.session_id,
            "merged_files": self.merged_files,
            "merge_commits": self.merge_commits,
            "last_merged_ts": self.last_merged_ts,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> IncrementalMergeState:
        """Deserialise from a dict read from the state file."""
        merged_files_raw = data.get("merged_files", [])
        if not isinstance(merged_files_raw, list):
            raise ValueError(f"merged_files must be a list, got {type(merged_files_raw).__name__}")
        merge_commits_raw = data.get("merge_commits", [])
        if not isinstance(merge_commits_raw, list):
            raise ValueError(f"merge_commits must be a list, got {type(merge_commits_raw).__name__}")
        last_merged_ts_raw = data.get("last_merged_ts", 0.0)
        if isinstance(last_merged_ts_raw, bool) or not isinstance(last_merged_ts_raw, (int, float)):
            raise ValueError(f"last_merged_ts must be a number, got {type(last_merged_ts_raw).__name__}")
        return cls(
            session_id=str(data.get("session_id", "")),
            merged_files=[str(f) for f in merged_files_raw],
            merge_commits=[str(c) for c in merge_commits_raw],
            last_merged_ts=float(last_merged_ts_raw),
        )


# ---------------------------------------------------------------------------
# State persistence helpers
# ---------------------------------------------------------------------------


def _state_path(runtime_dir: Path, session_id: str) -> Path:
    """Return the path of the state file for *session_id*."""
    return runtime_dir / _STATE_DIR_NAME / f"{session_id}.json"


def _load_state(runtime_dir: Path, session_id: str) -> IncrementalMergeState:
    """Load merge state from disk, returning an empty state on miss."""
    path = _state_path(runtime_dir, session_id)
    if not path.exists():
        return IncrementalMergeState(session_id=session_id)
    try:
        raw: object = json.loads(path.read_text())
        if isinstance(raw, dict):
            return IncrementalMergeState.from_dict(raw)  # type: ignore[arg-type]
    except Exception as exc:
        logger.warning("Failed to load incremental merge state for %s: %s", session_id, exc)
    return IncrementalMergeState(session_id=session_id)


def _save_state(runtime_dir: Path, state: IncrementalMergeState) -> None:
    """Persist *state* to disk (atomic write via temp file)."""
    state_dir = runtime_dir / _STATE_DIR_NAME
    state_dir.mkdir(parents=True, exist_ok=True)
    path = _state_path(runtime_dir, state.session_id)
    tmp_path = path.with_suffix(".tmp")
    try:
        tmp_path.write_text(json.dumps(state.to_dict(), indent=2))
        tmp_path.replace(path)
    except Exception as exc:
        logger.warning("Failed to save incremental merge state for %s: %s", state.session_id, exc)
        with contextlib.suppress(Exception):
            tmp_path.unlink(missing_ok=True)


def get_incremental_merge_state(runtime_dir: Path, session_id: str) -> IncrementalMergeState:
    """Return cumulative partial-merge state for *session_id*.

    Args:
        runtime_dir: Path to ``.sdd/runtime/``.
        session_id: The agent session identifier.

    Returns:
        :class:`IncrementalMergeState` loaded from disk; an empty state if no
        partial merges have been performed yet.
    """
    return _load_state(runtime_dir, session_id)


# ---------------------------------------------------------------------------
# Session lock
# ---------------------------------------------------------------------------


def _get_session_lock(session_id: str) -> threading.Lock:
    """Return (creating if needed) the per-session lock for *session_id*."""
    with _SESSION_LOCKS_GUARD:
        if session_id not in _SESSION_LOCKS:
            _SESSION_LOCKS[session_id] = threading.Lock()
        return _SESSION_LOCKS[session_id]


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def _files_committed_in_branch(workdir: Path, branch: str, files: list[str]) -> set[str]:
    """Return which of *files* are present (committed) in *branch*.

    Uses ``git ls-tree`` which is read-only and does not touch the index.

    Args:
        workdir: Main repository root.
        branch: Branch name to check (e.g. ``"agent/backend-abc123"``).
        files: Relative paths to test.

    Returns:
        Set of file paths that exist in *branch*.
    """
    if not files:
        return set()
    result = run_git(["ls-tree", "--name-only", "-r", branch, "--", *files], workdir)
    if not result.ok:
        logger.debug("ls-tree failed for branch %s: %s", branch, result.stderr.strip())
        return set()
    committed = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    return committed


def _checkout_files_from_branch(workdir: Path, branch: str, files: list[str]) -> list[str]:
    """Checkout *files* from *branch* into the working tree of *workdir*.

    Runs ``git checkout <branch> -- <files>``.  Returns the subset of files
    that failed (non-empty means partial or full failure).

    Args:
        workdir: Main repository root.
        branch: Source branch (e.g. ``"agent/backend-abc123"``).
        files: Files to copy into the working tree.

    Returns:
        List of files that could not be checked out.
    """
    # Without the option a name with ``*`` or ``[`` would match other files too.
    result = run_git(["--literal-pathspecs", "checkout", branch, "--", *files], workdir)
    if result.ok:
        return []
    # On failure, report all requested files as failed
    logger.warning("git checkout %s -- files failed: %s", branch, result.stderr.strip())
    return files.copy()


def _dirty_target_files(workdir: Path, files: list[str]) -> list[str]:
    """Return which of *files* the checkout would overwrite although only *workdir* has them.

    ``git checkout <branch> -- <files>`` replaces whatever is in the way: local
    edits, staged versions, files that git does not track or ignores, and even
    a directory. We must refuse the merge in that case.

    Args:
        workdir: Main repository root.
        files: Repo-relative paths the merge wants to overwrite.

    Returns:
        Subset of *files*, in the same order. An empty list means it is safe to
        proceed. All of them when git could not tell.
    """
    if not files:
        return []
    names = {name: posixpath.normpath(name) for name in files}
    # Not limited to *files*: git would read a name with ``*`` or ``[`` as a pattern.
    status, stderr = run_git_z(["status", "--porcelain", "-z", "--no-renames", "--untracked-files=no"], workdir)
    tracked, list_stderr = run_git_z(["ls-files", "-z"], workdir)
    # Status names start at the top of the repository, *files* at *workdir*.
    prefix, _ = run_git_z(["rev-parse", "--show-prefix"], workdir)
    # ``git checkout`` also overwrites changes that ``git status`` does not show.
    hidden = hidden_edits(workdir)
    if status is None or tracked is None or hidden is None or not prefix:
        logger.warning(
            "Cannot tell which files of %s are changed; refusing incremental merge: %s", workdir, stderr or list_stderr
        )
        return files.copy()
    top = prefix[0].removesuffix("\n")
    changed = {record[3:].removeprefix(top) for record in status if record[3:].startswith(top)} | set(hidden)
    known = set(tracked)
    return [
        name
        for name, path in names.items()
        if path in changed
        or (path not in known and os.path.lexists(workdir / path))
        or any(
            os.path.lexists(workdir / parent) and ((workdir / parent).is_symlink() or not (workdir / parent).is_dir())
            for parent in list(PurePosixPath(path).parents)[:-1]
        )
    ]


def _rev_parse(workdir: Path, ref: str) -> str:
    """Return the full SHA of *ref*, or empty string on failure."""
    result = run_git(["rev-parse", ref], workdir)
    return result.stdout.strip() if result.ok else ""


# ---------------------------------------------------------------------------
# Main public function
# ---------------------------------------------------------------------------


def incremental_merge_files(
    workdir: Path,
    runtime_dir: Path,
    session_id: str,
    files: list[str],
    message: str = "",
    *,
    merge_lock: threading.Lock | None = None,
    task_id: str = "",
    journal_path: str = "",
    worktree_root: str = "",
    audit_chain: AuditChainStore | None = None,
) -> IncrementalMergeResult:
    """Merge specific committed files from an agent's branch into the current branch.

    Copies the exact file contents from ``agent/<session_id>`` into the main
    repo's working tree and creates a git commit.  Only files that are already
    committed in the agent's branch are processed; others are returned as
    ``uncommitted_files``.

    This is designed to be called from the task-server route while the agent
    is still running.  The final full merge at agent-completion time will still
    happen - but because the incremental-merge state is recorded, you can
    choose to exclude already-merged files from the final merge diff (the
    responsibility lies with the orchestrator's merge logic).

    Args:
        workdir: Main repository root (not the worktree).
        runtime_dir: Path to ``.sdd/runtime/`` for state persistence.
        session_id: Agent session ID (branch = ``agent/<session_id>``).
        files: Repo-relative file paths to merge.  Must be committed in the
            agent's branch; uncommitted files are skipped.
        message: Commit message.  Auto-generated if empty.
        merge_lock: Optional external lock to hold during the git operations.
            Pass the :class:`MergeQueue`'s ``merge_lock`` to serialise all
            merge activity (incremental + final) across sessions.
        task_id: Task ID for admission control and refusal receipt.
        journal_path: Path to the run's event journal for read-set derivation.
        worktree_root: Worktree root for git operations.
        audit_chain: Audit chain store for anchoring refusal receipts.

    Returns:
        :class:`IncrementalMergeResult` describing what was merged.
    """
    if not files:
        return IncrementalMergeResult(
            success=False,
            merged_files=[],
            skipped_already_merged=[],
            uncommitted_files=[],
            conflicting_files=[],
            commit_sha="",
            error="No files specified",
        )

    session_lock = _get_session_lock(session_id)
    branch = f"agent/{session_id}"

    with session_lock:
        # Read-set admission check: refuse merge if read-set paths have changed
        if task_id and journal_path and worktree_root:
            try:
                base_commit = "HEAD"
                changed_paths = check_read_set_changed(
                    journal_path=journal_path,
                    worktree_root=worktree_root,
                    base_commit=base_commit,
                    target_branch=branch,
                )
                if changed_paths:
                    # Emit refusal receipt
                    if audit_chain:
                        # Get audit chain key for signing

                        from bernstein.core.security.audit_chain import AuditChainStore

                        sdd_dir = runtime_dir.parent
                        chain = AuditChainStore(sdd_dir / "runtime")
                        # Sign and persist the refusal receipt
                        receipt = refuse_read_set(
                            chain=chain,
                            sdd_dir=sdd_dir,
                            task_id=task_id,
                            base_commit=base_commit,
                            target_branch=branch,
                            changed_paths=changed_paths,  # type: ignore[arg-type]  # structural match between read_set_admission/read_set_receipt
                            private_key_pem="",
                            public_key_pem="",
                        )
                        receipt_str = json.dumps(receipt.to_dict())
                        logger.error(
                            "Read-set admission refused for task %s: %d path(s) changed. Refusal receipt: %s",
                            task_id,
                            len(changed_paths),
                            receipt_str,
                        )
                    else:
                        logger.error(
                            "Read-set admission refused for task %s: %d path(s) changed",
                            task_id,
                            len(changed_paths),
                        )
                    raise ReadSetAdmissionRefused(
                        f"Read-set changed: {len(changed_paths)} path(s) modified since base commit {base_commit}"
                    )
            except ReadSetAdmissionRefused:
                raise
            except Exception as exc:
                # Same contract as the refusal above: this branch only runs
                # for a task that declared a journal for admission, and an
                # admission question that could not be answered refuses
                # rather than admitting by default.
                raise ReadSetAdmissionRefused(
                    f"Read-set admission check could not run for task {task_id}: {exc}"
                ) from exc

        # Load current state to find already-merged files
        state = _load_state(runtime_dir, session_id)
        already_merged = set(state.merged_files)

        # Partition requested files
        already_merged_requested = [f for f in files if f in already_merged]
        candidates = [f for f in files if f not in already_merged]

        if not candidates:
            return IncrementalMergeResult(
                success=True,
                merged_files=[],
                skipped_already_merged=already_merged_requested,
                uncommitted_files=[],
                conflicting_files=[],
                commit_sha="",
                error="",
            )

        # Verify which candidates are committed in the agent's branch
        committed = _files_committed_in_branch(workdir, branch, candidates)
        uncommitted = [f for f in candidates if f not in committed]
        to_checkout = [f for f in candidates if f in committed]

        if not to_checkout:
            return IncrementalMergeResult(
                success=False,
                merged_files=[],
                skipped_already_merged=already_merged_requested,
                uncommitted_files=uncommitted,
                conflicting_files=[],
                commit_sha="",
                error=(f"None of the requested files are committed in {branch}. Commit them in the worktree first."),
            )

        # Perform the checkout under the external merge_lock (if provided).
        # The dirty-workdir check MUST run under the same lock as the checkout:
        # otherwise an operator edit that lands between the check and the
        # checkout would still be silently clobbered.
        def _do_merge() -> IncrementalMergeResult:
            unfinished = operation_in_progress(workdir)
            if unfinished is not None:
                # Our commit would conclude it with whatever is staged.
                return IncrementalMergeResult(
                    success=False,
                    merged_files=[],
                    skipped_already_merged=already_merged_requested,
                    uncommitted_files=uncommitted,
                    conflicting_files=[],
                    commit_sha="",
                    error=f"Refusing incremental merge: someone has a {unfinished} in progress in the main workdir",
                )
            dirty = _dirty_target_files(workdir, to_checkout)
            if dirty:
                logger.warning(
                    "Incremental merge aborted for %s: dirty target files in main workdir: %s",
                    session_id,
                    ", ".join(dirty),
                )
                return IncrementalMergeResult(
                    success=False,
                    merged_files=[],
                    skipped_already_merged=already_merged_requested,
                    uncommitted_files=uncommitted,
                    conflicting_files=[],
                    commit_sha="",
                    error=(
                        f"Refusing incremental merge: main workdir has uncommitted changes to "
                        f"{len(dirty)} target file(s) ({', '.join(dirty[:3])}"
                        f"{' ...' if len(dirty) > 3 else ''}). Commit, stash, or discard them first."
                    ),
                    dirty_files=dirty,
                )
            return _execute_incremental_merge(
                workdir,
                branch,
                to_checkout,
                message,
                session_id,
                already_merged_requested,
                uncommitted,
                state,
                runtime_dir,
            )

        if merge_lock is not None:
            with merge_lock:
                return _do_merge()
        return _do_merge()


def _execute_incremental_merge(
    workdir: Path,
    branch: str,
    to_checkout: list[str],
    message: str,
    session_id: str,
    already_merged_requested: list[str],
    uncommitted: list[str],
    state: Any,
    runtime_dir: Path,
) -> IncrementalMergeResult:
    """Checkout files from branch, commit, and persist merge state."""
    failed_files = _checkout_files_from_branch(workdir, branch, to_checkout)
    conflicting = failed_files
    merged = [f for f in to_checkout if f not in failed_files]

    if not merged:
        return IncrementalMergeResult(
            success=False,
            merged_files=[],
            skipped_already_merged=already_merged_requested,
            uncommitted_files=uncommitted,
            conflicting_files=conflicting,
            commit_sha="",
            error="All files conflicted during checkout",
        )

    # The file list reaches here from an API caller, so nothing upstream has
    # decided that these paths are deliverables. A run-configuration path is
    # refused before it is staged rather than restored after the commit, so
    # the invariant does not depend on this particular path remembering to
    # clean up afterwards (issue #4485).
    run_config_verdict = check_paths(merged)
    if not run_config_verdict.ok:
        logger.warning(
            "Incremental merge for session %s refused: %s",
            session_id,
            run_config_verdict.details,
        )
        return IncrementalMergeResult(
            success=False,
            merged_files=[],
            skipped_already_merged=already_merged_requested,
            uncommitted_files=uncommitted,
            conflicting_files=conflicting,
            commit_sha="",
            error=run_config_verdict.details,
        )

    run_git(["--literal-pathspecs", "add", "--", *merged], workdir)
    commit_msg = message or (
        f"Incremental merge from {branch}: " + (", ".join(merged[:3]) + (" …" if len(merged) > 3 else ""))
    )
    commit_result = _commit_only(workdir, merged, commit_msg)

    if not commit_result.ok:
        return _handle_failed_commit(
            commit_result,
            run_git(["--literal-pathspecs", "diff", "--cached", "--quiet", "HEAD", "--", *merged], workdir).ok,
            session_id,
            merged,
            already_merged_requested,
            uncommitted,
            conflicting,
        )

    commit_sha = _rev_parse(workdir, "HEAD")
    logger.info(
        "Incremental merge for session %s: %d file(s) merged, commit %s",
        session_id,
        len(merged),
        commit_sha[:8] if commit_sha else "?",
    )

    state.merged_files = sorted(set(state.merged_files) | set(merged))
    if commit_sha:
        state.merge_commits.append(commit_sha)
    state.last_merged_ts = time.time()
    _save_state(runtime_dir, state)

    return IncrementalMergeResult(
        success=True,
        merged_files=merged,
        skipped_already_merged=already_merged_requested,
        uncommitted_files=uncommitted,
        conflicting_files=conflicting,
        commit_sha=commit_sha,
        error="",
    )


def _commit_only(workdir: Path, names: list[str], message: str) -> GitResult:
    """Commit the staged version of *names*, and nothing else that is staged in *workdir*.

    ``git commit --only`` would take the files from the disk, where a mode, a
    link or a line ending can differ from what the agent committed. So the
    commit gets an index of its own: HEAD with our entries. Hooks see that one,
    and may change it.
    """
    # ``update-index`` reads names from the top of the repository, wherever it runs.
    staged, stderr = run_git_z(
        ["--literal-pathspecs", "ls-files", "--full-name", "--stage", "-z", "--", *names], workdir
    )
    if staged is None:
        return GitResult(returncode=1, stdout="", stderr=stderr)
    with tempfile.TemporaryDirectory(prefix="bernstein-index-") as tmp:
        env = os.environ | {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        prepared = run_git(["read-tree", "HEAD"], workdir, env=env)
        if not prepared.ok:
            return prepared
        updated, stderr = run_git_z(["update-index", "-z", "--index-info"], workdir, names=staged, env=env)
        if updated is None:
            return GitResult(returncode=1, stdout="", stderr=stderr)
        result = run_git(["commit", "-m", message], workdir, env=env)
    if result.ok:
        # A hook may have committed another version than the one we staged.
        run_git(["--literal-pathspecs", "reset", "--quiet", "HEAD", "--", *names], workdir)
    return result


def _handle_failed_commit(
    commit_result: Any,
    nothing_to_commit: bool,
    session_id: str,
    merged: list[str],
    already_merged_requested: list[str],
    uncommitted: list[str],
    conflicting: list[str],
) -> IncrementalMergeResult:
    """Handle a failed git commit during incremental merge."""
    if nothing_to_commit:
        logger.info(
            "Incremental merge for %s: no changes to commit (files identical in both branches)",
            session_id,
        )
        return IncrementalMergeResult(
            success=True,
            merged_files=merged,
            skipped_already_merged=already_merged_requested,
            uncommitted_files=uncommitted,
            conflicting_files=conflicting,
            commit_sha="",
            error="",
        )
    logger.warning("Incremental merge commit failed for %s: %s", session_id, commit_result.stderr.strip())
    return IncrementalMergeResult(
        success=False,
        merged_files=[],
        skipped_already_merged=already_merged_requested,
        uncommitted_files=uncommitted,
        conflicting_files=conflicting,
        commit_sha="",
        error=f"git commit failed: {commit_result.stderr.strip()}",
    )
