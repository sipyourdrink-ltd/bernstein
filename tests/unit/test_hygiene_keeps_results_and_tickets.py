"""Committing and merging results must keep what the commit drops, merges in progress and tickets.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from bernstein.cli.commands.stop_cmd import return_claimed_to_open
from bernstein.core.agents.agent_lifecycle import _save_partial_work
from bernstein.core.git.git_basic import safe_push
from bernstein.core.git.git_pr import merge_with_conflict_detection
from bernstein.core.git.incremental_merge import incremental_merge_files
from bernstein.core.git.worktree import WorktreeManager
from bernstein.core.orchestration.drain import AgentDrainStatus, DrainCoordinator
from bernstein.core.worktrees.classifier import classify_worktrees
from tests.unit._human_work_helpers import (
    SWEEPS,
    _all_saved,
    _clone_of_a_release,
    _commit_in_drain,
    _drain,
    _edit,
    _git,
    _locked,
    _saved,
    _spawner_without_a_manager_for,
    _worktree,
    needs_permissions,
)
from tests.unit._human_work_helpers import own_ignore_list as own_ignore_list
from tests.unit._human_work_helpers import repo as repo
from tests.unit._human_work_helpers import repo_with_deps as repo_with_deps

# --- Versions that only the index holds -----------------------------------------------------


def _conflict(worktree: Path) -> dict[int, bytes]:
    versions = {1: b"base\n", 2: b"only in stage two\r\n", 3: b"only in stage three\0"}
    lines = f"0 {'0' * 40}\tlocal.cfg\n"
    for stage, content in versions.items():
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=worktree, input=content, check=True, capture_output=True
        ).stdout.decode()
        lines += f"100644 {blob.strip()} {stage}\tlocal.cfg\n"
    subprocess.run(["git", "update-index", "--index-info"], cwd=worktree, input=lines.encode(), check=True)
    (worktree / "local.cfg").write_bytes(b"half resolved\n")
    return versions


def _saved_conflicts(repo: Path) -> dict[int, bytes]:
    (path,) = (repo / ".sdd" / "runtime" / "salvage").glob("*/conflicts.json")
    entries = json.loads(path.read_text(encoding="utf-8"))["files"]
    assert {entry["path"] for entry in entries} == {"local.cfg"}
    return {int(entry["stage"]): base64.b64decode(entry["base64"]) for entry in entries}


@pytest.mark.parametrize("sweep", SWEEPS)
def test_both_sides_of_a_merge_conflict_are_saved(repo: Path, sweep: str) -> None:
    worktree = _worktree(repo)
    versions = _conflict(worktree)

    SWEEPS[sweep](repo)

    if worktree.exists():
        assert sweep in {"hygiene", "gc"}
        assert len(_git(worktree, "ls-files", "--unmerged").splitlines()) == 3
    else:
        assert _saved_conflicts(repo) == versions
        assert _saved(repo, "modified.json") == {"local.cfg": b"half resolved\n"}


def test_a_conflict_that_cannot_be_read_keeps_the_worktree(repo: Path) -> None:
    worktree = _worktree(repo)
    blob = "1" * 40
    lines = f"0 {'0' * 40}\tlocal.cfg\n100644 {blob} 2\tlocal.cfg\n"
    subprocess.run(["git", "update-index", "--index-info"], cwd=worktree, input=lines.encode(), check=True)

    SWEEPS["stale"](repo)

    assert worktree.exists()
    assert not list((repo / ".sdd" / "runtime" / "salvage").glob("*"))


def test_drain_saves_what_its_commit_drops(repo: Path) -> None:
    (repo / ".gitattributes").write_text("local.cfg text eol=lf\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "attributes")
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only staged\n")
    _git(worktree, "add", "local.cfg")
    (worktree / "local.cfg").write_bytes(b"edited\r\n")

    assert _commit_in_drain(repo, worktree)
    assert _drain(repo) == 1

    assert _saved(repo, "modified.json") == {"local.cfg": b"edited\r\n"}
    (staged,) = (repo / ".sdd" / "runtime" / "salvage").glob("*/staged.patch")
    _git(repo, "apply", str(staged))
    assert (repo / "local.cfg").read_bytes() == b"only staged\n"


def test_drain_saves_a_merge_conflict_before_its_commit_ends_it(repo: Path) -> None:
    worktree = _worktree(repo)
    versions = _conflict(worktree)

    assert _commit_in_drain(repo, worktree)

    assert _saved_conflicts(repo) == versions


def test_drain_does_not_commit_what_it_cannot_copy(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only staged\n")
    _git(worktree, "add", "local.cfg")
    (worktree / "local.cfg").write_bytes(b"edited\n")
    (repo / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    (repo / ".sdd" / "runtime" / "salvage").write_text("no directory", encoding="utf-8")

    assert not _commit_in_drain(repo, worktree)

    assert _git(worktree, "show", ":local.cfg") == "only staged"
    assert _git(worktree, "log", "-1", "--format=%s") == "seed"


@pytest.mark.parametrize("place", [".", ".sdd/worktrees/orphan"])
def test_drain_commits_nothing_in_the_main_checkout(repo: Path, place: str) -> None:
    (repo / place).mkdir(parents=True, exist_ok=True)
    (repo / "local.cfg").write_text("mine\n", encoding="utf-8")

    assert not _commit_in_drain(repo, repo / place)

    assert _git(repo, "log", "-1", "--format=%s") == "seed"
    assert _git(repo, "status", "--porcelain") == "M local.cfg"


def test_an_incremental_merge_leaves_other_staged_files_alone(repo: Path) -> None:
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "agent.txt").write_text("agent\n", encoding="utf-8")
    _git(repo, "add", "agent.txt")
    _git(repo, "commit", "-m", "agent")
    _git(repo, "switch", "main")
    (repo / "local.cfg").write_text("mine\n", encoding="utf-8")
    _git(repo, "add", "local.cfg")
    runtime = repo / ".sdd" / "runtime"

    assert incremental_merge_files(repo, runtime, "s-1", ["agent.txt"]).success
    # Another session asks for a file that is the same on both branches.
    _git(repo, "branch", "agent/s-2", "agent/s-1")
    assert incremental_merge_files(repo, runtime, "s-2", ["agent.txt"]).success

    assert _git(repo, "show", "HEAD:agent.txt") == "agent"
    assert _git(repo, "show", "HEAD:local.cfg") == "committed"
    assert _git(repo, "diff", "--cached", "--name-only") == "local.cfg"


# --- The result of an accepted task -----------------------------------------------------------


@pytest.mark.parametrize("patched", [True, False])
def test_the_result_next_to_a_clone_is_committed(repo_with_deps: Path, patched: bool) -> None:
    worktree = _worktree(repo_with_deps)
    clone = _clone_of_a_release(repo_with_deps, worktree)
    if patched:
        _edit(clone)
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")

    assert _save_partial_work(Mock(get_worktree_path=Mock(return_value=worktree)), Mock(id="s-1", task_ids=[]))

    assert _git(worktree, "show", "HEAD:feature.py") == "feature"


def test_the_result_in_a_project_below_the_top_is_committed(repo: Path) -> None:
    """The agent had no worktree and worked in the checkout itself."""
    project = repo / "docs"
    (project / "guide.md").write_text("result\n", encoding="utf-8")

    assert _save_partial_work(Mock(get_worktree_path=Mock(return_value=project)), Mock(id="s-1", task_ids=[]))

    assert _git(repo, "show", "HEAD:docs/guide.md") == "result"


@pytest.mark.parametrize("inside", ["nothing", "a clean clone", "a repository with work"])
def test_only_a_merge_with_all_of_the_work_is_recorded(
    repo: Path, inside: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _worktree(repo)
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    if inside == "a clean clone":
        _git(worktree, "clone", str(repo), "inner")
    elif inside == "a repository with work":
        _git(worktree, "init", "inner")
        (worktree / "inner" / "code.txt").write_text("not ours to commit\n", encoding="utf-8")
    complete = inside != "a repository with work"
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

    assert _save_partial_work(spawner, Mock(id="s-1", task_ids=["T-1"]), report=messages.append)

    assert _git(worktree, "show", "--format=", "--name-only", "HEAD") == "feature.py"
    assert recorded == (["T-1"] if complete else [])
    assert ["inner/" in message for message in messages] == ([] if complete else [True])


def test_drain_commits_the_result_next_to_a_repository(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    _git(worktree, "init", "inner")
    (worktree / "inner" / "code.txt").write_text("only copy\n", encoding="utf-8")
    drain = DrainCoordinator(repo)

    assert drain._try_commit_worktree(
        AgentDrainStatus(session_id="s-1", role="backend", pid=0, status="exited", worktree_path=str(worktree))
    )
    assert _drain(repo) == 0

    assert _git(worktree, "show", "--format=", "--name-only", "HEAD") == "feature.py"
    assert (worktree / "inner" / "code.txt").read_text(encoding="utf-8") == "only copy\n"


def test_a_result_that_git_does_not_show_is_reported(
    repo: Path, own_ignore_list: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = WorktreeManager(repo, salvage_push=False).create("s-1")
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    (worktree / "auth").mkdir()
    (worktree / "auth" / "login.py").write_text("feature\n", encoding="utf-8")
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

    assert _save_partial_work(spawner, Mock(id="s-1", task_ids=["T-1"]), report=messages.append)

    assert _git(worktree, "show", "HEAD:feature.py") == "feature"
    assert recorded == []
    assert ["auth/login.py" in message for message in messages] == [True]


@pytest.mark.parametrize(
    "state", [".sdd/runs/s-1/journal.jsonl", ".claude/scheduled_tasks.json", ".claude/settings.local.json"]
)
def test_state_of_the_runner_does_not_prevent_the_record_of_a_merge(
    repo: Path, own_ignore_list: Path, state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Kimchi adapter writes the first one into every worktree. It is saved, but nobody asked for it."""
    manager = WorktreeManager(repo, salvage_push=False)
    worktree = manager.create("s-1")
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    (worktree / state).parent.mkdir(parents=True, exist_ok=True)
    (worktree / state).write_bytes(b"{}\n")
    # What ``bernstein init`` writes; the ``.sdd/`` of the fixture would hide the file from us as well.
    (worktree / ".gitignore").write_text(".sdd/runtime/\n", encoding="utf-8")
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

    assert _save_partial_work(spawner, Mock(id="s-1", task_ids=["T-1"]), report=messages.append)
    manager.cleanup("s-1")

    assert (recorded, messages) == (["T-1"], [])
    assert not worktree.exists()
    assert b"{}\n" in {content for _name, content in _all_saved(repo)}


def _start_merge(repo: Path) -> None:
    _git(repo, "switch", "-c", "other")
    (repo / "local.cfg").write_text("other\n", encoding="utf-8")
    _git(repo, "commit", "-am", "other")
    _git(repo, "switch", "main")
    (repo / "local.cfg").write_text("mine\n", encoding="utf-8")
    _git(repo, "commit", "-am", "mine")
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, "merge", "other")
    (repo / "local.cfg").write_text("resolved by hand\n", encoding="utf-8")


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("step", ["merge", "incremental merge", "push"])
def test_a_merge_that_someone_has_not_finished_is_not_aborted(
    repo: Path, tmp_path: Path, step: str, staged: bool
) -> None:
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "agent.txt").write_text("agent\n", encoding="utf-8")
    _git(repo, "add", "agent.txt")
    _git(repo, "commit", "-m", "agent")
    _git(repo, "init", "--bare", str(tmp_path / "remote"))
    _git(repo, "remote", "add", "origin", str(tmp_path / "remote"))
    _git(repo, "push", "origin", "agent/s-1:main")
    _git(repo, "switch", "main")
    _start_merge(repo)
    if staged:
        _git(repo, "add", "local.cfg")
    before = _git(repo, "status", "--porcelain")

    if step == "merge":
        assert not merge_with_conflict_detection(repo, "agent/s-1").success
    elif step == "push":
        assert not safe_push(repo, "main").ok
    else:
        assert not incremental_merge_files(repo, repo / ".sdd" / "runtime", "s-1", ["agent.txt"]).success

    assert _git(repo, "status", "--porcelain") == before
    assert (repo / ".git" / "MERGE_HEAD").exists()
    assert (repo / "local.cfg").read_text(encoding="utf-8") == "resolved by hand\n"


def test_a_finished_session_saves_what_its_commit_drops(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only staged\n")
    _git(worktree, "add", "local.cfg")
    (worktree / "local.cfg").write_bytes(b"edited\n")

    assert _save_partial_work(Mock(get_worktree_path=Mock(return_value=worktree)), Mock(id="s-1", task_ids=[]))

    assert _git(worktree, "show", "HEAD:local.cfg") == "edited"
    (staged,) = (repo / ".sdd" / "runtime" / "salvage").glob("*/staged.patch")
    _git(repo, "apply", str(staged))
    assert (repo / "local.cfg").read_bytes() == b"only staged\n"


def test_a_finished_session_does_not_commit_what_it_cannot_copy(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"edited\n")
    (repo / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    (repo / ".sdd" / "runtime" / "salvage").write_text("no directory", encoding="utf-8")

    assert not _save_partial_work(Mock(get_worktree_path=Mock(return_value=worktree)), Mock(id="s-1", task_ids=[]))

    assert _git(worktree, "log", "-1", "--format=%s") == "seed"
    assert _git(worktree, "status", "--porcelain") == "M local.cfg"


@needs_permissions
@pytest.mark.parametrize("closed", [".", ".."])
def test_a_worktree_we_may_not_enter_does_not_stop_the_drain(repo: Path, closed: str) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only copy\n")

    with _locked((worktree / closed).resolve()):
        assert not _commit_in_drain(repo, worktree)
        assert _drain(repo) == 0
        _spawner_without_a_manager_for(repo, worktree)
        assert not [row for row in classify_worktrees(repo, measure_size=False) if row.is_reapable]

    assert (worktree / "local.cfg").read_bytes() == b"only copy\n"


# --- What an incremental merge commits ---------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "mode", "content"),
    [
        ("core.fileMode=false", "100755", b"#!/bin/sh\n"),
        ("core.symlinks=false", "120000", b"local.cfg"),
        ("core.autocrlf=true", "100644", b"one\r\ntwo\r\n"),
    ],
)
def test_an_incremental_merge_commits_what_the_agent_committed(
    repo: Path, setting: str, mode: str, content: bytes
) -> None:
    """With these settings, usual on Windows, the file on disk differs from the one in the commit."""
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=content, check=True, capture_output=True
    ).stdout.decode()
    _git(repo, "switch", "-c", "agent/s-1")
    _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob.strip()},new")
    _git(repo, "commit", "-m", "agent")
    _git(repo, "switch", "-f", "main")
    _git(repo, "config", *setting.split("="))

    assert incremental_merge_files(repo, repo / ".sdd" / "runtime", "s-1", ["new"]).success

    assert _git(repo, "ls-tree", "HEAD", "new") == _git(repo, "ls-tree", "agent/s-1", "new")
    assert _git(repo, "status", "--porcelain") == ""


def test_an_incremental_merge_below_the_top_commits_the_file_it_was_asked_for(repo: Path) -> None:
    (repo / "guide.md").write_text("another file\n", encoding="utf-8")
    _git(repo, "add", "guide.md")
    _git(repo, "commit", "-m", "same name")
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "docs" / "guide.md").write_text("agent\n", encoding="utf-8")
    _git(repo, "commit", "-am", "agent")
    _git(repo, "switch", "main")
    project = repo / "docs"

    assert incremental_merge_files(project, project / ".sdd" / "runtime", "s-1", ["guide.md"]).success

    assert _git(repo, "show", "HEAD:docs/guide.md") == "agent"
    assert _git(repo, "show", "HEAD:guide.md") == "another file"
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.skipif(sys.platform == "win32", reason="the hook is a shell script")
def test_an_incremental_merge_leaves_nothing_behind_when_a_hook_reformats(repo: Path) -> None:
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "local.cfg").write_text("agent   \n", encoding="utf-8")
    _git(repo, "commit", "-am", "agent")
    _git(repo, "switch", "main")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho agent > local.cfg\ngit add local.cfg\n", encoding="utf-8")
    hook.chmod(0o755)

    assert incremental_merge_files(repo, repo / ".sdd" / "runtime", "s-1", ["local.cfg"]).success

    assert _git(repo, "show", "HEAD:local.cfg") == "agent"
    assert _git(repo, "status", "--porcelain") == ""


# --- Tickets -----------------------------------------------------------------------------------


@pytest.mark.parametrize("stop", ["hard stop", "drain"])
def test_a_ticket_saved_again_after_we_took_it_survives(
    repo: Path, stop: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    backlog = repo / ".sdd" / "backlog"
    for name in ("claimed", "open"):
        (backlog / name).mkdir(parents=True)
        (backlog / name / "T-1.yaml").write_text(f"{name}\n", encoding="utf-8")
    monkeypatch.chdir(repo)

    with caplog.at_level("WARNING"):
        if stop == "drain":
            DrainCoordinator(repo)._move_tickets()
        else:
            assert return_claimed_to_open() == 0

    assert (backlog / "open" / "T-1.yaml").read_text(encoding="utf-8") == "open\n"
    assert (backlog / "claimed" / "T-1.yaml").read_text(encoding="utf-8") == "claimed\n"
    assert "T-1.yaml" in caplog.text


def test_a_ticket_survives_when_the_directories_are_the_same(repo: Path) -> None:
    backlog = repo / ".sdd" / "backlog"
    (backlog / "open").mkdir(parents=True)
    (backlog / "open" / "T-1.yaml").write_text("only copy\n", encoding="utf-8")
    (backlog / "claimed").symlink_to(backlog / "open", target_is_directory=True)

    DrainCoordinator(repo)._move_tickets()

    assert (backlog / "open" / "T-1.yaml").read_text(encoding="utf-8") == "only copy\n"


def test_a_ticket_in_another_encoding_does_not_stop_the_drain(repo: Path) -> None:
    claimed = repo / ".sdd" / "backlog" / "claimed"
    claimed.mkdir(parents=True)
    (claimed / "T-1.yaml").write_bytes("# Prüfen\n".encode("latin-1"))
    (claimed / "T-2.yaml").write_text("# Check\n", encoding="utf-8")

    DrainCoordinator(repo)._move_tickets()

    assert not list(claimed.iterdir())
    assert len(list((repo / ".sdd" / "backlog").glob("*/T-*.yaml"))) == 2


def test_a_ticket_with_the_same_first_word_as_a_closed_one_goes_back(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = repo / ".sdd" / "backlog"
    for name in ("claimed/feat-x.md", "claimed/2026-05-07-b.md", "closed/feat-foo.md", "closed/2026-05-07-a.md"):
        (backlog / name).parent.mkdir(parents=True, exist_ok=True)
        (backlog / name).write_text(name, encoding="utf-8")
    monkeypatch.chdir(repo)

    assert return_claimed_to_open() == 2

    assert (backlog / "open" / "feat-x.md").read_text(encoding="utf-8") == "claimed/feat-x.md"
    assert (backlog / "open" / "2026-05-07-b.md").is_file()


def test_another_version_of_a_closed_ticket_is_kept_next_to_it(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backlog = repo / ".sdd" / "backlog"
    for name in ("claimed", "closed"):
        (backlog / name).mkdir(parents=True)
        (backlog / name / "12-a.md").write_text(name, encoding="utf-8")
    monkeypatch.chdir(repo)

    assert return_claimed_to_open() == 0

    assert (backlog / "closed" / "12-a.md").read_text(encoding="utf-8") == "closed"
    assert (backlog / "closed" / "12-a-2.md").read_text(encoding="utf-8") == "claimed"
    assert not list((backlog / "claimed").iterdir())
