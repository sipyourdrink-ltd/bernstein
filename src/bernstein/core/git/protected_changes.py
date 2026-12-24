"""Hold agent work that changes protected files until a person approves it.

An approval covers one commit. The merge compares that commit with the one it
is about to land (:func:`bernstein.core.git.git_pr.merge_with_conflict_detection`)
and a pull request pushes exactly that commit, so work added after the answer
needs an answer of its own.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bernstein.core.git.git_basic import run_git
from bernstein.core.git.git_pr import LIST_CHANGES, MERGED_KINDS, forbidden_for_merge
from bernstein.core.security.protected_paths import protected_paths
from bernstein.core.security.sanitize import sanitize_log

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from bernstein.core.git.git_basic import GitResult
    from bernstein.core.tasks.models import AgentSession

logger = logging.getLogger(__name__)

__all__ = ["ChangeUnreadableError", "ProtectedChange", "ProtectedChangeGate", "changed_files", "commit_of"]


class ChangeUnreadableError(RuntimeError):
    """Git could not say what a commit changes, so nobody can approve it."""


@dataclass(frozen=True)
class ProtectedChange:
    """What one agent commit does to protected files.

    Attributes:
        session_id: The agent session that made the change.
        task_id: The task the question is asked under.
        commit: The commit an approval covers.
        files: The protected files it changes.
        diff: The diff of those files.
    """

    session_id: str
    task_id: str
    commit: str
    files: tuple[str, ...]
    diff: str


def commit_of(repo: Path, rev: str) -> str:
    """Return the full id of the commit *rev* names, or an empty string."""
    try:
        result = run_git(["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], repo, timeout=10)
    except (subprocess.SubprocessError, OSError):
        return ""
    return result.stdout.strip() if result.ok else ""


def changed_files(repo: Path, commit: str, *, base: str = "HEAD", kinds: str = "") -> list[str]:
    """Return every file *commit* changes since its history left *base*.

    A renamed file counts under both names. When the two histories share more
    than one starting point, the changes since each of them count. *kinds*
    limits the answer to some kinds of change, in the letters of
    ``git diff --diff-filter``.

    Raises:
        ChangeUnreadableError: Git could not answer.
    """
    options = [f"--diff-filter={kinds}"] if kinds else []
    names: dict[str, None] = {}
    for start in _starting_points(repo, commit, base):
        listed = _git([*LIST_CHANGES, *options, start, commit], repo)
        names.update(dict.fromkeys(name for name in listed.stdout.split("\0") if name))
    return list(names)


def _starting_points(repo: Path, commit: str, base: str) -> list[str]:
    # Exit code 1 means the histories share nothing: compare with base itself.
    shared = _git(["merge-base", "--all", base, commit], repo, accept=(0, 1))
    return shared.stdout.split() or [base]


def _diff_of(repo: Path, commit: str, files: list[str]) -> str:
    # --text and --no-ext-diff: attributes and settings must not hide a change
    # from the person who reads it.
    options = ["--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--text"]
    return "".join(
        _git(["--literal-pathspecs", "diff", *options, start, commit, "--", *files], repo).stdout
        for start in _starting_points(repo, commit, "HEAD")
    )


def _git(args: list[str], repo: Path, *, accept: tuple[int, ...] = (0,)) -> GitResult:
    try:
        result = run_git(args, repo, timeout=60)
    except (subprocess.SubprocessError, OSError) as exc:
        raise ChangeUnreadableError(str(exc)) from exc
    if result.returncode not in accept:
        raise ChangeUnreadableError(result.stderr.strip() or f"git exited with {result.returncode}")
    return result


class ProtectedChangeGate:
    """Asks a person once about every agent commit that changes protected files."""

    def __init__(self) -> None:
        self._ask: Callable[[ProtectedChange], bool] | None = None
        self._answers: dict[str, tuple[str, bool]] = {}
        self._pushable: dict[str, str] = {}

    def set_reviewer(self, ask: Callable[[ProtectedChange], bool]) -> None:
        """Install the function that puts a change to a person. Without one, every such change is refused."""
        self._ask = ask

    def earlier_answer(self, session_id: str) -> bool | None:
        """Return the last answer for a session, or None when nothing was asked."""
        answer = self._answers.get(session_id)
        return None if answer is None else answer[1]

    def approved_commit(self, session_id: str) -> str:
        """Return the commit a person approved for a session, or an empty string."""
        commit, approved = self._answers.get(session_id, ("", False))
        return commit if approved else ""

    def commit_to_push(self, session_id: str) -> str:
        """Return the commit a pull request for this session may publish, or an empty string."""
        return self._pushable.get(session_id, "")

    def review(self, session: AgentSession, repo: Path, commit: str, *, for_push: bool = False) -> bool | None:
        """Return the person's answer about *commit*, or None when there is nothing to ask.

        Args:
            session: The agent session whose work is about to land.
            repo: The repository the work lands in.
            commit: The commit that would land. Empty when it does not exist.
            for_push: The commit is about to be published for a pull request
                rather than merged here.
        """
        answer = self._review(session, repo, commit, for_push=for_push)
        if for_push:
            self._pushable[session.id] = "" if answer is False else commit
        return answer

    def _review(self, session: AgentSession, repo: Path, commit: str, *, for_push: bool) -> bool | None:
        earlier = self._answers.get(session.id)
        if earlier is not None and commit in ("", earlier[0]):
            return earlier[1]
        if not commit:
            return False if for_push else None
        try:
            files = protected_paths(changed_files(repo, commit))
            # The merge refuses to add or change some files whatever a person
            # says, so asking about them would only make the run wait.
            if not files or (not for_push and forbidden_for_merge(changed_files(repo, commit, kinds=MERGED_KINDS))):
                return None
            change = ProtectedChange(
                session_id=session.id,
                task_id=session.task_ids[0] if session.task_ids else session.id,
                commit=commit,
                files=tuple(files),
                diff=_diff_of(repo, commit, files),
            )
            answer = self._ask is not None and self._ask(change)
        except Exception as exc:
            logger.error("Holding the work of agent %s: %s", sanitize_log(session.id), sanitize_log(str(exc)))
            answer = False
        self._answers[session.id] = (commit, answer)
        return answer
