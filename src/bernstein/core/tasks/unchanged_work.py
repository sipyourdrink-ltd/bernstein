"""Whether an agent changed anything, and whether its task had to (#8472).

A task without completion signals is done because its agent says so. The part of
that claim git can check is that something changed: when the task had to change
files and the agent left its worktree as it found it, the task is retried with
that reason instead of being recorded as done.

The evidence is the worktree. A merge makes its branch look untouched and the
cleanup deletes it, often before the task is judged, so
:func:`note_worktree_change` reads it first and keeps the answer on the session.
The answer is per agent: tasks that shared one share its change.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.quality.janitor import _NOOP_TASK_TYPES  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
from bernstein.core.tasks.artifact_completion import is_artifact_mode
from bernstein.core.tasks.models import TaskType

if TYPE_CHECKING:
    from collections.abc import Iterable

    from bernstein.core.tasks.models import AgentSession, Task

logger = logging.getLogger(__name__)

#: The name ``run_janitor`` gives the same finding.
EMPTY_DIFF_SIGNAL = "attribution:empty_diff"

#: Roles that plan or judge and leave the files to others.
_HANDS_OFF_ROLES = frozenset({"manager", "vp", "visionary", "analyst", "reviewer", "adversary"})

#: Roles that judge unless the task names files or is a fix.
_ON_REQUEST_ROLES = frozenset({"architect", "qa", "security"})


def must_change_files(task: Task, known_tasks: Iterable[Task] = ()) -> bool:
    """Return whether *task* can only be done by changing files.

    Tasks that are checked another way are not: those with completion signals,
    those that deliver an artifact, and the types the janitor exempts. Neither
    is a task that was split, whose work is in its subtasks, nor a migration
    chunk, which is cut by glob and can hold files that need nothing.

    Args:
        task: The task that is being judged.
        known_tasks: Every task of the run, to find the subtasks of *task*.
    """
    if task.completion_signals or is_artifact_mode(task) or task.task_type in _NOOP_TASK_TYPES:
        return False
    if task.role in _HANDS_OFF_ROLES or "swarm_plan_id" in task.metadata:
        return False
    if any(other.parent_task_id == task.id for other in known_tasks):
        return False
    if task.role in _ON_REQUEST_ROLES:
        return bool(task.owned_files) or task.task_type is TaskType.FIX
    return True


def fork_point(worktree: Path) -> str | None:
    """Return the commit *worktree* was branched off at.

    The first entry of ``git worktree list`` is always the main checkout, whose
    HEAD is the branch task work merges back into. ``None`` for anything but a
    linked worktree: git answers in the main checkout and in every directory
    below it as well, but about the main checkout. ``None`` too when git could
    not be run.
    """
    try:
        return _fork_point(worktree)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("fork point of %s not read: %s", worktree, exc)
        return None


def _fork_point(worktree: Path) -> str | None:
    """:func:`fork_point`, raising when git could not be run."""
    code, listing = _git(worktree, "worktree", "list", "--porcelain")
    if code != 0:
        return None
    main, *linked = (entry.splitlines() for entry in listing.split("\n\n"))
    if worktree.resolve() not in [Path(entry[0].removeprefix("worktree ")) for entry in linked]:
        return None
    main_head = next((line.removeprefix("HEAD ") for line in main if line.startswith("HEAD ")), "")
    if not main_head:
        return None
    code, base = _git(worktree, "merge-base", "HEAD", main_head)
    return base if code == 0 and base else None


def worktree_changed(worktree: Path | None) -> bool | None:
    """Return whether *worktree* holds anything the commit it started from does not.

    ``None`` when git cannot tell: not a worktree of its own, or commits that
    are merged already, after which the branch reads like one that never had any.

    Raises:
        OSError, subprocess.SubprocessError: git did not give a reading, which
            says nothing about the worktree either way.
    """
    # Lazy: agent_lifecycle imports this module.
    from bernstein.core.agents.agent_lifecycle import _filtered_worktree_status  # pyright: ignore[reportPrivateUsage]

    if worktree is None or not worktree.is_dir():
        return None
    start = _fork_point(worktree)
    if start is None:
        return None
    committed, _ = _git(worktree, "diff", "--quiet", start, "HEAD")
    status_ok, uncommitted = _filtered_worktree_status(worktree)
    if committed == 1 or uncommitted:
        return True
    if committed != 0 or not status_ok:
        raise OSError(f"git diff or git status failed in {worktree}")
    if _is_merged(worktree, start):
        return None
    return False


def _is_merged(worktree: Path, start: str) -> bool:
    """Return whether *worktree* may have had commits that the main checkout now contains.

    Its HEAD is then the fork point, as it is when nothing was committed, and
    only the reflog knows whether it was ever anywhere else. Without a reflog
    the answer is the cautious ``True``.
    """
    code, head = _git(worktree, "rev-parse", "HEAD")
    if code == 0 and head != start:
        return False
    code, heads = _git(worktree, "reflog", "show", "--format=%H", "HEAD")
    return code != 0 or set(heads.split()) != {start}


def _git(worktree: Path, *args: str) -> tuple[int, str]:
    """Run git in *worktree* and return its exit code and output; raises when it could not run."""
    git_args, git_env = agent_git(args, worktree)
    done = subprocess.run(
        ["git", *git_args],
        cwd=worktree,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        **git_env,
    )
    return done.returncode, done.stdout.strip()


def note_worktree(session: AgentSession, worktree: Path | None) -> bool | None:
    """Keep on *session* whether *worktree* changed, as git sees it now.

    A change that was seen stands, because a merge hides it. "No change" does
    not: an agent with several tasks can still commit after one of them was
    looked at, so it is read again as long as the worktree exists. After the
    worktree is gone the last reading stands. So it does when git fails, and
    while HEAD is the commit the orchestrator made of a worktree it had read as
    unchanged: what that commit holds is not the agent's work. An agent that
    ran on another machine is not judged by its local worktree.

    Never raises: it runs in the middle of a merge and cleanup.

    Returns:
        What git said now, ``None`` when nothing was read.
    """
    if session.worktree_changed is True or session.runtime_backend != "local":
        return None
    try:
        if worktree is None or not worktree.is_dir():
            return None
        if session.wip_commit and _git(worktree, "rev-parse", "HEAD") == (0, session.wip_commit):
            return None
        session.worktree_changed = worktree_changed(worktree)
    except Exception as exc:
        logger.warning("Could not read the worktree of agent %s: %s", session.id, exc)
        return None
    return session.worktree_changed


def note_worktree_change(spawner: Any, session: AgentSession) -> bool | None:
    """Call :func:`note_worktree` for the worktree *spawner* holds for *session*."""
    return note_worktree(session, spawner.get_worktree_path(session.id))


def agent_of(orch: Any, task_id: str) -> AgentSession | None:
    """Return the last agent that had *task_id*, also when it is dead.

    The tasks of a dead agent are released before they are judged, so the
    sessions themselves are asked when the index no longer knows.
    """
    session: AgentSession | None = orch._find_session_for_task(task_id)
    if session is not None:
        return session
    had_it = [agent for agent in orch._agents.values() if task_id in agent.task_ids]
    return max(had_it, key=lambda agent: agent.spawn_ts, default=None)


def changed_nothing(orch: Any, task: Task, session: AgentSession | None) -> bool:
    """Return whether *task* had to change files and git is sure that *session* did not."""
    if session is None:
        return False
    note_worktree_change(orch._spawner, session)
    if session.worktree_changed is not False:
        return False
    return must_change_files(task, getattr(orch, "_latest_tasks_by_id", {}).values())


def no_change_reason(orch: Any, task: Task, session: AgentSession) -> str:
    """Return the failure reason for a task whose agent changed nothing."""
    seen = (
        "no commits and no edited or new files in its worktree"
        if session.runtime_backend == "local"
        else "no commits from its sandbox"
    )
    return f"Agent {session.id} finished without changing anything: git sees {seen}" + _merged_with_sibling(orch, task)


def _merged_with_sibling(orch: Any, task: Task) -> str:
    """Name the merge that may already hold the work of *task*, or return ``""``.

    An agent with several tasks has one branch, so merging it for one task also
    merges what the agent had committed for the others. Their retries then find
    nothing left to change. git cannot tell whose work a commit is, hence "may",
    and the task is still not done. Nothing is named once the orchestrator no
    longer holds that agent's session.
    """
    # A retry is a new task: the shared agent had the one it descends from.
    lineage = {task.id, task.metadata.get("original_task_id"), task.metadata.get("retry_of")}
    shared = [
        agent
        for agent in orch._agents.values()
        if agent.merge_commit and len(agent.task_ids) > 1 and lineage.intersection(agent.task_ids)
    ]
    if not shared:
        return ""
    agent = max(shared, key=lambda candidate: candidate.spawn_ts)
    siblings = [task_id for task_id in agent.task_ids if task_id not in lineage]
    had = f", which also had {'task' if len(siblings) == 1 else 'tasks'} {', '.join(siblings)}," if siblings else ""
    return f". Merge {agent.merge_commit[:9]} of agent {agent.id}{had} may already contain this work"
