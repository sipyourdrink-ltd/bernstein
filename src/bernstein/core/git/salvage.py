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

``.sdd/`` is ignored by git, so neither step sees the runner log an agent
leaves in its worktree. :func:`preserve_runner_logs` copies that separately.

The functions here are intentionally best-effort: any exception raised by
a salvage step is logged and swallowed so that cleanup itself never fails
because of a salvage failure - we'd rather lose the salvage than block the
orchestrator.
"""

from __future__ import annotations

import filecmp
import glob
import json
import logging
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from bernstein.core.git.git_basic import run_git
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


@dataclass(frozen=True)
class SalvageResult:
    """Outcome of a salvage attempt.

    Attributes:
        salvaged: True if anything was salvaged (dirty state was present
            and was successfully captured in at least one location).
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


def _collect_status(worktree_path: Path) -> tuple[bool, list[str]]:
    """Return ``(has_changes, untracked_files)`` for the worktree.

    Uses ``git status --porcelain`` which already honours ``.gitignore``
    - ignored files do not appear in the output.

    Args:
        worktree_path: Path to the worktree directory.

    Returns:
        Tuple of (has_changes, untracked_files).  ``has_changes`` is True
        when the output is non-empty.  ``untracked_files`` lists paths
        prefixed with ``??`` in the porcelain output.
    """
    result = run_git(["status", "--porcelain"], worktree_path, timeout=_SALVAGE_TIMEOUT_S)
    if not result.ok:
        return False, []
    untracked: list[str] = []
    has_any = False
    for raw in result.stdout.splitlines():
        if not raw.strip():
            continue
        has_any = True
        if raw.startswith("?? "):
            untracked.append(raw[3:].strip())
    return has_any, untracked


def _salvage_dir(repo_root: Path, session_id: str, ts: int) -> Path:
    """Return (and create) the per-session salvage directory.

    Layout: ``.sdd/runtime/salvage/<session-id>-<timestamp>/``.
    """
    base = repo_root / _SALVAGE_DIR_REL
    out = base / f"{session_id}-{ts}"
    out.mkdir(parents=True, exist_ok=True)
    return out


def _write_patch_fallback(
    worktree_path: Path,
    repo_root: Path,
    session_id: str,
    untracked_files: list[str],
    ts: int,
    diff_text: str,
) -> tuple[Path | None, list[str]]:
    """Dump the worktree's dirty state to a filesystem salvage directory.

    Produces two artefacts inside ``.sdd/runtime/salvage/<id>-<ts>/``:

    - ``diff.patch``: pre-captured ``git diff HEAD`` (tracked modifications
      only).  Must be captured *before* the branch path runs because
      ``_try_salvage_branch`` commits the work and advances HEAD.
    - ``untracked.json``: list of untracked file paths *and* their raw
      bytes base64-encoded so the content is recoverable without needing
      the original worktree.

    Args:
        worktree_path: Path to the dirty worktree.
        repo_root: Repository root used to resolve the salvage directory.
        session_id: Agent session identifier.
        untracked_files: Untracked paths previously collected from
            ``git status --porcelain``.
        ts: Unix timestamp used in the salvage directory name.
        diff_text: Pre-captured diff contents (``git diff HEAD``).

    Returns:
        Tuple of (salvage directory path, errors).  The path is ``None``
        if nothing was saved.
    """
    errors: list[str] = []
    out_dir = _salvage_dir(repo_root, session_id, ts)

    # 1. Tracked diff - pre-captured so it reflects the worktree state *before*
    #    the branch path committed the changes.
    patch_path = out_dir / "diff.patch"
    try:
        patch_path.write_text(diff_text, encoding="utf-8")
    except OSError as exc:
        errors.append(f"write diff.patch: {exc}")
        return None, errors

    # 2. Untracked files - dump name + base64 bytes so binary blobs survive.
    import base64

    untracked_payload: list[dict[str, str]] = []
    for rel in untracked_files:
        src = worktree_path / rel
        if not src.is_file():
            continue
        try:
            raw = src.read_bytes()
        except OSError as exc:
            errors.append(f"read untracked {rel}: {exc}")
            continue
        untracked_payload.append(
            {
                "path": rel,
                "base64": base64.b64encode(raw).decode("ascii"),
            }
        )
    try:
        (out_dir / "untracked.json").write_text(
            json.dumps({"session_id": session_id, "files": untracked_payload}, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        errors.append(f"write untracked.json: {exc}")

    # 3. Human-readable marker so operators can spot the salvage at a glance.
    try:
        (out_dir / "README.txt").write_text(
            "Salvaged uncommitted worktree state.\n"
            f"session_id: {session_id}\n"
            f"timestamp: {ts}\n"
            f"untracked_count: {len(untracked_payload)}\n"
            "\n"
            "Restore with:\n"
            "  git apply diff.patch\n"
            '  python -c \'import json,base64,os;d=json.load(open("untracked.json"));\\\n'
            '    [open(f["path"],"wb").write(base64.b64decode(f["base64"])) for f in d["files"]]\'\n',
            encoding="utf-8",
        )
    except OSError as exc:
        errors.append(f"write README.txt: {exc}")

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
    # A path may contain a newline, so ask for NUL-ended records. Git before 2.36 has no ``-z``.
    separator = "\0"
    result = run_git(["worktree", "list", "--porcelain", "-z"], repo_root, timeout=10)
    if not result.ok:
        separator = "\n"
        result = run_git(["worktree", "list", "--porcelain"], repo_root, timeout=10)
    if not result.ok:
        logger.warning("git could not list the worktrees of %s: %s", repo_root, result.stderr.strip())
        return None
    # Git prints real paths with forward slashes, whatever link leads to the checkout.
    return {
        Path(line.removeprefix("worktree ")).resolve()
        for line in result.stdout.split(separator)
        if line.startswith("worktree ")
    }


def holds_unregistered_work(path: Path, registered: set[Path]) -> bool:
    """Return True when *path* is not a worktree git lists and is not just our leftovers.

    Salvage needs a registered worktree, so whatever else is in such a directory
    would be lost for good. Known to be ours are the ``.git`` pointer file of a
    former worktree and, under ``.sdd/runtime`` and ``.sdd/logs``, what is named
    after the session. A link counts as work: its target is somewhere we never
    created. So does anything that cannot be read.
    """
    if path.is_symlink():
        return True
    try:
        if path.resolve() in registered:
            return False
        for child in path.iterdir():
            if child.is_symlink():
                return True
            if child.name == ".git" and child.is_file():
                if not child.read_text(encoding="utf-8", errors="replace").startswith("gitdir:"):
                    return True
            elif not (child.name == ".sdd" and child.is_dir()) or _holds_foreign_state(child, path.name):
                return True
    except OSError:
        return True
    return False


def _holds_foreign_state(sdd: Path, session_id: str) -> bool:
    """Return True when *sdd* holds a file that is not named after *session_id*."""

    def _raise(exc: OSError) -> None:
        raise exc

    for root, dirs, files in os.walk(sdd, onerror=_raise):
        here = Path(root)
        if any((here / name).is_symlink() for name in dirs):
            return True
        for name in files:
            parts = (here / name).relative_to(sdd).parts
            named_after_session = any(
                part == session_id
                or part.startswith(f"{session_id}.")
                or (part.startswith(session_id) and part.endswith(".log"))
                for part in parts[1:]
            )
            if (here / name).is_symlink() or parts[0] not in {"runtime", "logs"} or not named_after_session:
                return True
    return False


def hidden_edits(checkout: Path) -> list[str] | None:
    """Return tracked files whose changes ``git status`` does not show in *checkout*.

    A file with the skip-worktree or assume-unchanged bit looks clean whatever
    it contains. The comparison runs on a copy of the index without the bits, so
    *checkout* stays as it is. Files a sparse checkout leaves out are not
    edits, and neither is the ``CLAUDE.md`` we generated ourselves.

    Returns:
        Paths relative to *checkout*, or ``None`` when git could not answer.
    """
    listing = run_git(["ls-files", "-v", "-z"], checkout, timeout=_SALVAGE_TIMEOUT_S)
    if not listing.ok:
        return None
    flagged = [item[2:] for item in listing.stdout.split("\0") if item and (item[0] == "S" or item[0].islower())]
    if any("\ufffd" in name for name in flagged):
        return None  # The name did not survive decoding, so the file cannot be checked.
    present = [name for name in flagged if os.path.lexists(checkout / name)]
    if "CLAUDE.md" in present and claude_md_origin(checkout / "CLAUDE.md") == "generated":
        present.remove("CLAUDE.md")
    if not present:
        return []
    index = run_git(["rev-parse", "--path-format=absolute", "--git-path", "index"], checkout, timeout=10)
    if not index.ok:
        return None
    with tempfile.TemporaryDirectory(prefix="bernstein-index-") as tmp:
        copy = Path(tmp) / "index"
        try:
            shutil.copyfile(index.stdout.rstrip("\n"), copy)
        except OSError as exc:
            logger.warning("Could not read the index of %s: %s", checkout, exc)
            return None
        env = os.environ | {"GIT_INDEX_FILE": str(copy)}
        if not _clear_hiding_bits(checkout, present, env=env):
            return None
        diff = run_git(["diff", "--name-only", "-z", "--no-ext-diff"], checkout, timeout=_SALVAGE_TIMEOUT_S, env=env)
    if not diff.ok:
        return None
    changed = set(diff.stdout.split("\0"))
    return [name for name in present if name in changed]


def _clear_hiding_bits(checkout: Path, names: list[str], *, env: dict[str, str] | None = None) -> bool:
    """Make git look at *names* again. Git takes one kind of bit per call."""
    return all(
        run_git(
            ["update-index", flag, "-z", "--stdin"],
            checkout,
            timeout=_SALVAGE_TIMEOUT_S,
            input_data="".join(f"{name}\0" for name in names),
            env=env,
        ).ok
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
        if hidden is None or (hidden and not _clear_hiding_bits(worktree_path, hidden)):
            logger.error("salvage: cannot tell which files of %s are changed", worktree_path)
            return SalvageResult(salvaged=False, had_changes=True, errors=["hidden edits could not be read"])
        has_changes, untracked = _collect_status(worktree_path)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("salvage: status probe failed for %s: %s", session_id, exc)
        return SalvageResult(salvaged=False, had_changes=False, errors=[f"status probe: {exc}"])

    if not has_changes:
        return SalvageResult(salvaged=False, had_changes=False)

    ts = int(time.time())
    branch: str | None = None
    pushed = False
    patch_path: Path | None = None

    # 0. Capture the diff BEFORE the branch path - ``_try_salvage_branch``
    #    commits the dirty state, which advances HEAD and makes ``git diff HEAD``
    #    empty.  We still want the fs fallback to contain the real diff.
    diff_r = run_git(["diff", "HEAD"], worktree_path, timeout=_SALVAGE_TIMEOUT_S)
    diff_text = diff_r.stdout if diff_r.ok else ""
    if not diff_r.ok:
        errors.append(f"git diff HEAD (pre-capture): {diff_r.stderr.strip()}")

    # 1. Try the branch path first (preferred).
    try:
        branch, pushed, branch_errors = _try_salvage_branch(worktree_path, repo_root, session_id, push=push)
        errors.extend(branch_errors)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("salvage: branch path failed for %s: %s", session_id, exc)
        errors.append(f"branch path: {exc}")

    # 2. Always write the filesystem patch fallback.  Cheap insurance - even
    #    a successful branch push can be overwritten or force-deleted later.
    try:
        patch_path, patch_errors = _write_patch_fallback(
            worktree_path,
            repo_root,
            session_id,
            untracked,
            ts,
            diff_text,
        )
        errors.extend(patch_errors)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("salvage: patch fallback failed for %s: %s", session_id, exc)
        errors.append(f"patch fallback: {exc}")

    salvaged = branch is not None or patch_path is not None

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
            "Failed to salvage uncommitted work for session %s - changes may be lost. errors=%s",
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
