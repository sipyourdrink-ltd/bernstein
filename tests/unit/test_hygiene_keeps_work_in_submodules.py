"""Cleanup must not remove work in submodules.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from bernstein.core.agents.agent_lifecycle import _save_partial_work
from bernstein.core.git.worktree import WorktreeManager
from tests.unit._human_work_helpers import (
    SWEEPS,
    _commit,
    _commit_in_drain,
    _edit,
    _git,
    _hide_edit,
    _worktree_with_a_submodule,
)
from tests.unit._human_work_helpers import repo as repo


def _stash(module: Path) -> None:
    _edit(module)
    _git(module, "-c", "user.name=T", "-c", "user.email=t@example.com", "stash")


@pytest.mark.parametrize("sweep", SWEEPS)
@pytest.mark.parametrize("change", [_edit, _hide_edit, _commit, _stash])
def test_no_sweep_removes_work_in_a_submodule(repo: Path, sweep: str, change) -> None:
    worktree = _worktree_with_a_submodule(repo)
    _git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    module = worktree / "vendor"
    if change is _hide_edit:
        _edit(module)
        _git(module, "update-index", "--skip-worktree", "code.txt")
    else:
        change(module)
    if change is _commit:
        # The commit of the worktree names it, so that git sees no difference.
        _git(worktree, "add", "-f", "vendor")
        _git(worktree, "commit", "-m", "newer submodule")
    before = _git(module, "rev-parse", "--all"), (module / "code.txt").read_bytes()

    SWEEPS[sweep](repo)

    assert (_git(module, "rev-parse", "--all"), (module / "code.txt").read_bytes()) == before


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_file_where_a_submodule_would_go_survives(repo: Path, sweep: str) -> None:
    notes = _worktree_with_a_submodule(repo) / "vendor" / "notes.txt"
    notes.write_text("only copy\n", encoding="utf-8")

    SWEEPS[sweep](repo)

    assert notes.read_text(encoding="utf-8") == "only copy\n"


@pytest.mark.parametrize("set_up", [True, False])
def test_an_unchanged_submodule_does_not_keep_the_worktree(repo: Path, set_up: bool) -> None:
    worktree = _worktree_with_a_submodule(repo)
    if set_up:
        _git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")

    WorktreeManager(repo, salvage_push=False).cleanup("s-1")

    assert not worktree.exists()


@pytest.mark.parametrize("sweep", SWEEPS)
def test_commits_of_a_removed_submodule_keep_the_worktree(repo: Path, sweep: str) -> None:
    worktree = _worktree_with_a_submodule(repo)
    _git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    _commit(worktree / "vendor")
    mine = _git(worktree / "vendor", "rev-parse", "HEAD")
    _git(worktree, "rm", "-f", "vendor")
    _git(worktree, "commit", "-m", "remove the submodule")
    history = Path(_git(worktree, "rev-parse", "--absolute-git-dir")) / "modules" / "vendor"

    SWEEPS[sweep](repo)

    assert _git(repo, f"--git-dir={history}", f"--work-tree={repo}", "cat-file", "-t", mine) == "commit"


# --- The result of an accepted task -----------------------------------------------------------


@pytest.mark.parametrize("pushed", [True, False])
@pytest.mark.parametrize("way", ["drain", "session"])
def test_a_result_with_a_submodule_commit_is_committed_only_when_others_can_get_it(
    repo: Path, way: str, pushed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _worktree_with_a_submodule(repo)
    _git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    _git(worktree, "config", "-f", ".gitmodules", "submodule.vendor.ignore", "none")
    _git(worktree, "commit", "-am", "show changes of the submodule")
    _commit(worktree / "vendor")
    if pushed:
        _git(worktree / "vendor", "push", "origin", "HEAD:refs/heads/fix")
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    before = _git(worktree, "rev-parse", "HEAD")
    recorded: list[str] = []
    monkeypatch.setattr(
        "bernstein.core.replay.review_board.record_task_merged",
        lambda _recorder, *, task_id, **_details: recorded.append(task_id),
    )
    messages: list[str] = []
    spawner = Mock(
        get_worktree_path=Mock(return_value=worktree),
        reap_completed_agent=Mock(return_value=Mock(success=True, merge_commit="abc")),
    )

    if way == "drain":
        committed = _commit_in_drain(repo, worktree)
    else:
        committed = _save_partial_work(spawner, Mock(id="s-1", task_ids=["T-1"]), report=messages.append)
        assert recorded == (["T-1"] if pushed else [])
        assert ["on no remote" in message for message in messages] == ([] if pushed else [True])

    assert committed is pushed
    assert (_git(worktree, "rev-parse", "HEAD") != before) is pushed
