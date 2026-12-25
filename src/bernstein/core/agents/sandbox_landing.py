"""Put the commits of a sandboxed agent on its host branch (#8550).

A sandboxed agent commits in a clone of its own, and the sync-back fetches that
clone into ``refs/remotes/sandbox/<session-id>/*``. Everything that judges and
lands work reads the agent's host worktree and its branch ``agent/<session-id>``,
so the fetched commits are moved there before the task is judged. They then pass
the same checks, gates and merge as the work of an agent that ran in the worktree.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.tasks.unchanged_work import fork_point

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.tasks.models import AgentSession

logger = logging.getLogger(__name__)

#: Branch made inside the sandbox for an agent that left its HEAD detached.
DETACHED_BRANCH = "bernstein-detached-head"


@dataclass
class SandboxWork:
    """What is known about the commits of one per-spawn sandbox."""

    #: Set once the sandbox is being destroyed: nothing more will be retrieved.
    retrieval_over: threading.Event = field(default_factory=threading.Event)
    retrieved: bool = False
    #: Branch the sandbox had checked out when its commits were retrieved.
    head_branch: str = ""
    failure: str = ""
    #: ``None`` until settled; then why the work cannot be merged, or ``""``.
    problem: str | None = None


def sandbox_problem(spawner: Any, session: AgentSession) -> str:
    """Settle the sandbox of *session* and return why its work cannot land.

    Returns ``""`` when it can, when the agent ran in no sandbox of its own,
    and for a spawner that knows of no sandboxes.
    """
    settle = getattr(spawner, "settle_sandbox_work", None)
    problem = settle(session) if callable(settle) else ""
    return problem if isinstance(problem, str) else ""


def land_sandbox_work(session: AgentSession, work: SandboxWork, *, workdir: Path, worktree: Path | None) -> str:
    """Move the host branch of *session* to the commits its sandbox made.

    Sets ``session.worktree_changed`` from the fetched commits.

    Args:
        session: The agent whose sandbox is gone.
        work: What the sync-back recorded.
        workdir: The run's checkout.
        worktree: The agent's host worktree, if it has one.

    Returns:
        ``""`` when the branch holds the work or there is none, otherwise why
        the commits cannot be merged. The task is then not done.
    """
    if not work.retrieved:
        reason = work.failure or "the log has no reason"
        return f"the commits of its sandbox were not retrieved ({reason})"
    try:
        return _land(session, work.head_branch, workdir, worktree)
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            f"git could not move the commits of its sandbox onto agent/{session.id} ({exc}); "
            f"they wait in refs/remotes/sandbox/{session.id}/"
        )


def _land(session: AgentSession, head_branch: str, workdir: Path, worktree: Path | None) -> str:
    prefix = f"refs/remotes/sandbox/{session.id}/"
    own_branch = f"agent/{session.id}"
    run_dir = worktree if worktree is not None and worktree.is_dir() else workdir
    # A branch the sandbox only got from the host holds nothing the host lacks.
    new = [
        ref
        for ref in _output(run_dir, "for-each-ref", "--format=%(refname)", prefix).splitlines()
        if _output(run_dir, "rev-list", "--max-count=1", ref, "--not", "HEAD", "--branches")
    ]
    if not new:
        session.worktree_changed = False
        return ""

    session.worktree_changed = True
    waiting = ", ".join(new)
    preferred = [prefix + name for name in (own_branch, head_branch) if name and prefix + name in new]
    if not preferred and len(new) > 1:
        return f"its sandbox holds commits on several branches and none is the one it was on; they wait in {waiting}"
    chosen = preferred[0] if preferred else new[0]
    if run_dir != worktree:
        return f"it has no host worktree to merge from; the commits of its sandbox wait in {waiting}"
    if _output(worktree, "symbolic-ref", "--quiet", "HEAD") != f"refs/heads/{own_branch}":
        return f"its host worktree is not on {own_branch}; the commits of its sandbox wait in {waiting}"

    # Moving the branch must not drop a commit that only it holds. A sandbox
    # that rebased is not a descendant, which is fine for a branch with none.
    holders = _output(worktree, "for-each-ref", "--contains", "HEAD", "--format=%(refname)", "refs/heads/")
    if set(holders.splitlines()) <= {f"refs/heads/{own_branch}"} and not _succeeds(
        worktree, "merge-base", "--is-ancestor", "HEAD", chosen
    ):
        return f"{own_branch} has commits of its own; the commits of its sandbox wait in {waiting}"
    _output(worktree, "reset", "--keep", chosen)

    start = fork_point(worktree)
    session.worktree_changed = start is None or not _succeeds(worktree, "diff", "--quiet", start, "HEAD")
    logger.info("Agent %s: %s now holds %s from its sandbox", session.id, own_branch, chosen)
    others = [ref for ref in new if ref != chosen]
    if others:
        logger.warning("Agent %s: only %s is merged, not %s", session.id, chosen, ", ".join(others))
    return ""


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    git_args, git_env = agent_git(args, cwd)
    return subprocess.run(
        ["git", *git_args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        **git_env,
    )


def _succeeds(cwd: Path, *args: str) -> bool:
    return _run(cwd, *args).returncode == 0


def _output(cwd: Path, *args: str) -> str:
    done = _run(cwd, *args)
    if done.returncode != 0:
        raise OSError(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout.strip()
