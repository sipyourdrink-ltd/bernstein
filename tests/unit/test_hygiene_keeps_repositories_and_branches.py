"""Cleanup must not remove other repositories, or drop branches and salvaged commits.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from bernstein.core.git.git_hygiene import safe_force_delete_branch
from bernstein.core.git.worktree import preserve_branch_to_graveyard
from tests.unit._human_work_helpers import (
    SWEEPS,
    _git,
    _saved,
    _worktree,
)
from tests.unit._human_work_helpers import repo as repo


@pytest.mark.parametrize("sweep", SWEEPS)
def test_no_sweep_removes_a_repository_inside_a_worktree(repo: Path, sweep: str) -> None:
    """A commit of the worktree would keep a link to it and none of its files."""
    inner = _worktree(repo) / "inner"
    inner.mkdir()
    _git(inner, "init", "-b", "main")
    (inner / "own.txt").write_text("only copy\n", encoding="utf-8")

    SWEEPS[sweep](repo)

    assert (inner / "own.txt").read_text(encoding="utf-8") == "only copy\n"
    assert not (repo / ".sdd" / "runtime" / "salvage").exists()


def _bare(place: Path, source: Path) -> Path:
    place.parent.mkdir(parents=True, exist_ok=True)
    _git(source, "clone", "--bare", str(source), str(place))
    return place


@pytest.mark.parametrize("ignored", [True, False])
@pytest.mark.parametrize("sweep", SWEEPS)
def test_no_sweep_removes_a_bare_repository_with_commits(repo: Path, tmp_path: Path, sweep: str, ignored: bool) -> None:
    """It has no ``.git``, and git does not mention it in an ignored directory."""
    (repo / ".gitignore").write_text(".sdd/\ncache/\n", encoding="utf-8")
    _git(repo, "commit", "-am", "ignore")
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-b", "main")
    _git(source, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "only copy")
    commit = _git(source, "rev-parse", "HEAD")
    bare = _bare(_worktree(repo) / ("cache" if ignored else "kept") / "own.git", source)
    shutil.rmtree(source)

    SWEEPS[sweep](repo)

    assert _git(bare, "cat-file", "-t", commit) == "commit"


@pytest.mark.parametrize("pushed", [True, False])
@pytest.mark.parametrize("sweep", ["stale", "session", "drain", "spawner", "gc"])
def test_a_tracked_bare_repository_goes_unless_someone_pushed_to_it(
    repo: Path, tmp_path: Path, sweep: str, pushed: bool
) -> None:
    (repo / ".gitignore").write_text(".sdd/\nfixture.git/\n", encoding="utf-8")
    _git(repo, "commit", "-am", "ignore")
    _bare(repo / "fixture.git", repo)
    _git(repo, "add", "-f", "fixture.git")
    _git(repo, "commit", "-m", "fixture")
    worktree = _worktree(repo)
    bare = worktree / "fixture.git"
    (bare / "refs" / "heads").mkdir(parents=True, exist_ok=True)  # Git does not track empty directories.
    if pushed:
        work = tmp_path / "work"
        _git(repo, "clone", str(bare), str(work))
        _git(work, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "only copy")
        _git(work, "push", "origin", "HEAD:refs/heads/mine")
        shutil.rmtree(work)

    SWEEPS[sweep](repo)

    assert worktree.exists() == pushed
    if pushed:
        assert _git(bare, "log", "-1", "--format=%s", "mine") == "only copy"


def _cache_with_a_push(repo: Path, tmp_path: Path, kind: str) -> tuple[Path, str]:
    """A build cache in a worktree. Someone cloned from it and pushed a commit back."""
    cache = _worktree(repo) / ".sdd" / "cache.git"
    _git(repo, "clone", kind, str(repo), str(cache))
    work = tmp_path / "work"
    _git(repo, "clone", str(cache), str(work))
    _git(work, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "only copy")
    _git(work, "push", "origin", "HEAD:refs/heads/mine")
    commit = _git(work, "rev-parse", "HEAD")
    shutil.rmtree(work)
    return cache, commit


@pytest.mark.parametrize("later", [[], [["pack-refs", "--all"]], [["gc"]], [["gc"], ["fetch"]], [["fetch"], ["gc"]]])
@pytest.mark.parametrize("kind", ["--bare", "--mirror"])
def test_a_commit_that_someone_pushed_to_a_build_cache_keeps_the_worktree(
    repo: Path, tmp_path: Path, kind: str, later: list[list[str]]
) -> None:
    cache, commit = _cache_with_a_push(repo, tmp_path, kind)
    for command in later:
        _git(cache, *command)

    SWEEPS["session"](repo)

    assert _git(cache, "cat-file", "-t", commit) == "commit"


@pytest.mark.parametrize("later", [[], [["fetch"]], [["fetch"], ["gc"]]])
@pytest.mark.parametrize("kind", ["--bare", "--mirror"])
def test_a_build_cache_goes_with_the_worktree(repo: Path, kind: str, later: list[list[str]]) -> None:
    wt = _worktree(repo)
    cache = wt / ".sdd" / "cache.git"
    _git(repo, "tag", "-a", "v1", "-m", "v1")
    _git(repo, "clone", kind, str(repo), str(cache))
    if later:
        _git(repo, "commit", "--allow-empty", "-m", "newer")
    for command in later:
        _git(cache, *command)

    SWEEPS["session"](repo)

    assert not wt.exists()


@pytest.mark.parametrize("kind", ["empty", "tracked"])
@pytest.mark.parametrize("sweep", ["stale", "session"])
def test_a_bare_repository_without_work_goes_with_the_worktree(
    repo: Path, tmp_path: Path, sweep: str, kind: str
) -> None:
    """A project can have one as a test fixture. That one is committed like any other file."""
    if kind == "tracked":
        bare = _bare(repo / "tests" / "fixture.git", repo)
        (bare / "refs" / "heads" / "keep").write_text("", encoding="utf-8")
        _git(repo, "add", "-f", "tests")
        _git(repo, "commit", "-m", "fixture")
        wt = _worktree(repo)
        assert (wt / "tests" / "fixture.git" / "refs").is_dir()
    else:
        wt = _worktree(repo)
        (wt / ".sdd").mkdir()
        _git(wt, "init", "--bare", str(wt / ".sdd" / "new.git"))

    SWEEPS[sweep](repo)

    assert not wt.exists()


@pytest.mark.parametrize("sweep", ["stale", "session"])
def test_a_branch_stays_when_the_graveyard_cannot_take_it(
    repo: Path, sweep: str, caplog: pytest.LogCaptureFixture
) -> None:
    wt = _worktree(repo)
    (wt / "own.txt").write_text("only copy\n", encoding="utf-8")
    _git(wt, "add", "own.txt")
    _git(wt, "commit", "-m", "work")
    commit = _git(wt, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/graveyard", "HEAD")  # No ref below this name is possible now.

    SWEEPS[sweep](repo)

    assert _git(repo, "rev-parse", "refs/heads/agent/s-1") == commit
    assert "Keeping branch agent/s-1" in caplog.text


@pytest.mark.parametrize("sweep", ["stale", "session"])
def test_a_branch_goes_when_only_the_bundle_failed(repo: Path, sweep: str) -> None:
    """The graveyard ref keeps the commits."""
    wt = _worktree(repo)
    _git(wt, "commit", "--allow-empty", "-m", "work")
    commit = _git(wt, "rev-parse", "HEAD")
    (repo / ".sdd" / "graveyard").mkdir()
    (repo / ".sdd" / "graveyard").chmod(0o500)
    try:
        SWEEPS[sweep](repo)
    finally:
        (repo / ".sdd" / "graveyard").chmod(0o700)

    assert _git(repo, "for-each-ref", "--format=%(objectname)", "refs/graveyard/") == commit
    assert _git(repo, "branch", "--list", "agent/s-1") == ""


@pytest.mark.parametrize("sweep", ["stale", "session"])
def test_a_second_salvage_keeps_the_first_one(repo: Path, sweep: str) -> None:
    """A replay uses the same session names again."""
    commits = []
    for text in ("first\n", "second\n", "third\n"):
        wt = _worktree(repo)
        (wt / "own.txt").write_text(text, encoding="utf-8")
        SWEEPS[sweep](repo)
        assert not wt.exists()
        commits.append(_git(repo, "rev-parse", "salvage/s-1"))
        assert _git(repo, "show", "salvage/s-1:own.txt") == text.strip()

    kept = _git(repo, "for-each-ref", "--format=%(objectname)", "refs/heads/salvage/").splitlines()
    assert sorted(kept) == sorted(commits)


def test_a_salvage_on_top_of_the_earlier_one_adds_no_branch(repo: Path) -> None:
    wt = _worktree(repo)
    _git(wt, "branch", "salvage/s-1")
    (wt / "own.txt").write_text("more\n", encoding="utf-8")

    SWEEPS["session"](repo)

    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/salvage/") == "refs/heads/salvage/s-1"


def test_a_worktree_goes_only_with_a_copy_when_the_earlier_salvage_cannot_be_kept(repo: Path) -> None:
    earlier = _git(repo, "commit-tree", "-m", "earlier", "HEAD^{tree}")
    _git(repo, "branch", "salvage/s-1", earlier)
    _git(repo, "branch", f"salvage/s-1-earlier-{earlier}/in-the-way")
    wt = _worktree(repo)
    (wt / "own.txt").write_text("new\n", encoding="utf-8")

    SWEEPS["session"](repo)

    assert _git(repo, "rev-parse", "salvage/s-1") == earlier
    assert _saved(repo, "untracked.json") == {"own.txt": b"new\n"}


def test_a_second_branch_in_the_graveyard_keeps_the_first_one(repo: Path) -> None:
    """A replay uses the name of a session again, and that can be in the same second."""
    commits, bundles = [], set()
    for text in ("first", "second", "third"):
        commits.append(_git(repo, "commit-tree", "-m", text, "HEAD^{tree}"))
        _git(repo, "branch", "--force", "agent/s-1", commits[-1])
        for _again in range(2):
            bundles.add(preserve_branch_to_graveyard(repo, "s-1", now=1_000_000_000))

    kept = _git(repo, "for-each-ref", "--format=%(objectname)", "refs/graveyard/").splitlines()
    assert sorted(kept) == sorted(commits)
    heads = [_git(repo, "bundle", "list-heads", str(bundle)).split()[0] for bundle in bundles]
    assert sorted(heads) == sorted(commits)


def test_the_journal_names_the_newest_of_many_entries_in_the_graveyard(repo: Path) -> None:
    from bernstein.core.agents.agent_lifecycle import _salvage_ref

    commit = ""
    for number in range(11):
        commit = _git(repo, "commit-tree", "-m", str(number), "HEAD^{tree}")
        _git(repo, "branch", "--force", "agent/s-1", commit)
        preserve_branch_to_graveyard(repo, "s-1", now=1_000_000_000)

    found = _salvage_ref(repo, "s-1")

    assert found is not None
    assert found[1] == commit


def test_a_second_rescue_in_a_run_keeps_the_first_one(repo: Path) -> None:
    commits = []
    for text in ("first", "second"):
        commits.append(_git(repo, "commit-tree", "-m", text, "HEAD^{tree}"))
        _git(repo, "branch", "agent/s-1", commits[-1])
        deleted, _ = safe_force_delete_branch(repo, "agent/s-1", run_id="run")
        assert deleted

    kept = _git(repo, "for-each-ref", "--format=%(objectname)", "refs/rescue/").splitlines()
    assert sorted(kept) == sorted(commits)


@pytest.mark.parametrize("sweep", SWEEPS)
def test_no_sweep_removes_a_separate_repository(repo: Path, sweep: str) -> None:
    other = repo / ".sdd" / "worktrees" / "s-1"
    other.mkdir(parents=True)
    _git(other, "init", "-b", "main")
    _git(other, "config", "user.email", "test@example.com")
    _git(other, "config", "user.name", "Test User")
    _git(other, "commit", "--allow-empty", "--no-gpg-sign", "-m", "own history")

    SWEEPS[sweep](repo)

    assert _git(other, "log", "--format=%s") == "own history"
