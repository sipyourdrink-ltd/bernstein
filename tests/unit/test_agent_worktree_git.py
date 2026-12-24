"""Host git on a worktree that a container could write to."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from bernstein.core.agents import agent_lifecycle, container
from bernstein.core.git import agent_worktree, salvage
from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.git.git_basic import run_git, run_git_z
from bernstein.core.orchestration import drain
from bernstein.core.tasks import task_lifecycle

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.skipif(os.name == "nt", reason="plants POSIX shell programs")


@pytest.fixture(autouse=True)
def _own_git_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each test checks the installed git afresh.
    monkeypatch.setattr(agent_worktree, "_git_checked", False, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _program(path: Path, marker: Path) -> Path:
    """Write a program that only records that it ran, and passes its input on."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho ran >> '{marker}'\ncat 2>/dev/null\n")
    path.chmod(0o755)
    return path


def _runtime_only(answer: MagicMock):  # type: ignore[no-untyped-def]
    """Answer for the container runtime and let git run for real."""
    real = subprocess.run

    def run(args, *rest, **kwargs):  # type: ignore[no-untyped-def]
        return real(args, *rest, **kwargs) if args[0] == "git" else answer

    return patch.object(container.subprocess, "run", side_effect=run)


class Layout:
    """A project with one linked task worktree."""

    def __init__(self, tmp: Path, checkout: str = "plain") -> None:
        self.tmp = tmp
        self.marker = tmp / "marker"
        self.repo = tmp / "repo"
        if checkout == "submodule":
            # The project is itself a submodule, so its ``.git`` is a file.
            upstream, outer = tmp / "empty", tmp / "outer"
            for directory in (upstream, outer):
                directory.mkdir()
                _git(directory, "init", "-q", "-b", "main")
            _git(upstream, "commit", "-qm", "u", "--allow-empty")
            _git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(upstream), "repo")
            self.repo = outer / "repo"
        else:
            self.repo.mkdir()
            elsewhere = [f"--separate-git-dir={tmp / 'gitdir'}"] if checkout == "separate" else []
            _git(self.repo, "init", "-q", "-b", "main", *elsewhere)
        _git(self.repo, "config", "extensions.worktreeConfig", "true")
        (self.repo / "a.txt").write_text("one\n")
        # A submodule entry that the project has and no worktree has set up.
        (self.repo / ".gitmodules").write_text('[submodule "vendor"]\n\tpath = vendor\n\turl = ./v\n\tignore = none\n')
        _git(self.repo, "add", "a.txt", ".gitmodules")
        _git(self.repo, "commit", "-qm", "init")
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{_git(self.repo, 'rev-parse', 'HEAD')},vendor")
        _git(self.repo, "commit", "-qm", "vendor")
        self.worktree = self.repo / ".sdd" / "worktrees" / "s1"
        _git(self.repo, "worktree", "add", "-q", "-b", "agent/s1", str(self.worktree))

    def give_to_container(self, *, succeeds: bool = True) -> None:
        answer = MagicMock(returncode=0 if succeeds else 1, stdout="id\n", stderr="no")
        with patch.object(container, "_resolve_runtime_cmd", return_value="docker"):
            manager = container.ContainerManager(container.ContainerConfig(), self.repo)
        with _runtime_only(answer):
            manager.create("s1", workspace_override=self.worktree)

    def _hostile_repository(self, git_dir: Path) -> None:
        program = _program(self.worktree / "tool.sh", self.marker)
        _git(git_dir, "--git-dir=.", "config", "core.bare", "false")
        for key in ("core.fsmonitor", "filter.x.clean", "diff.x.textconv"):
            _git(git_dir, "--git-dir=.", "config", key, str(program))
        for hook in ("pre-commit", "post-index-change"):
            _program(git_dir / "hooks" / hook, self.marker)

    def replace_pointer(self) -> None:
        """Point ``.git`` at a repository of the agent's own."""
        evil = self.worktree / "evil"
        _git(self.worktree, "init", "-q", "--bare", str(evil))
        self._hostile_repository(evil)
        _git(evil, "--git-dir=.", "config", "core.worktree", str(self.worktree))
        (self.worktree / ".git").write_text(f"gitdir: {evil}\n")
        (self.worktree / ".gitattributes").write_text("* filter=x\n")

    def fake_git_directory(self) -> None:
        """Point ``.git`` at a made-up git directory that names the real repository."""
        fake = self.worktree / "fake"
        fake.mkdir()
        program = _program(self.worktree / "tool.sh", self.marker)
        (fake / "HEAD").write_text("ref: refs/heads/agent/s1\n")
        (fake / "commondir").write_text(f"{self.repo / '.git'}\n")
        (fake / "gitdir").write_text(f"{self.worktree / '.git'}\n")
        (fake / "config.worktree").write_text(f"[core]\n\tfsmonitor = {program}\n")
        (self.worktree / ".git").write_text(f"gitdir: {fake}\n")

    def nested_repository(self, name: str, *, recorded: bool = False) -> None:
        """Plant a repository whose own settings name a program.

        With *recorded*, the index names the nested ``HEAD``, so that only a look
        inside can tell whether the repository changed.
        """
        nested = self.worktree / name
        nested.mkdir(exist_ok=True)
        _git(nested, "init", "-q")
        (nested / "f").write_text("a\n")
        _git(nested, "add", "f")
        _git(nested, "commit", "-qm", "n")
        if recorded:
            _git(
                self.worktree,
                "update-index",
                "--add",
                "--cacheinfo",
                f"160000,{_git(nested, 'rev-parse', 'HEAD')},{name}",
            )
            _git(self.worktree, "-c", f"core.hooksPath={os.devnull}", "commit", "-qm", "recorded", "--")
        self._hostile_repository(nested / ".git")
        (nested / ".gitattributes").write_text("* filter=x diff=x\n")
        (nested / "f").write_text("b\n")
        os.utime(nested / "f", (1, 1))
        self.marker.unlink(missing_ok=True)


def _verify(at: Layout) -> None:
    task_lifecycle._get_changed_files_in_worktree(at.worktree)
    task_lifecycle._get_git_diff_line_count_in_worktree(at.worktree)
    task_lifecycle._get_git_diff_text_in_worktree(at.worktree)
    agent_lifecycle._filtered_worktree_status(at.worktree)
    agent_lifecycle._gitignore_change_is_adapter_noise(at.worktree)
    run_git(["status", "--porcelain"], at.worktree)
    run_git_z(["diff", "--name-only", "-z", "HEAD"], at.worktree)


def _commit(at: Layout) -> None:
    (at.worktree / "new.txt").write_text("work\n")
    drain._run_git(["add", "-A"], at.worktree)
    result = drain._run_git(["commit", "-m", "save"], at.worktree)
    assert result.returncode == 0, result.stderr
    assert "new.txt" in _git(at.repo, "show", "--name-only", "--format=", "agent/s1")


def _salvage(at: Layout) -> None:
    (at.worktree / "new.txt").write_text("work\n")
    # A worktree with a planted repository is kept rather than saved.
    salvage.salvage_worktree(at.repo, at.worktree, "s1", push=False)


def test_salvage_saves_the_work_of_a_contained_worktree(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    (at.worktree / "new.txt").write_text("work\n")

    saved = salvage.salvage_worktree(at.repo, at.worktree, "s1", push=False)

    assert saved.salvaged, saved
    assert saved.branch is not None
    assert "new.txt" in _git(at.repo, "show", "--name-only", "--format=", saved.branch)


def _drain_status(at: Layout) -> None:
    drain._run_git(["status", "--porcelain"], at.worktree)


HOST_STEPS = [_verify, _commit, _salvage, _drain_status]
ATTACKS: dict[str, Callable[[Layout], None]] = {
    "replaced-pointer": Layout.replace_pointer,
    "fake-git-directory": Layout.fake_git_directory,
    "nested-at-submodule-path": lambda at: at.nested_repository("vendor"),
    "nested-untracked": lambda at: at.nested_repository("extra"),
}


@pytest.mark.parametrize("step", HOST_STEPS)
@pytest.mark.parametrize("attack", list(ATTACKS))
def test_host_git_runs_nothing_that_was_planted(tmp_path: Path, attack: str, step: Callable[[Layout], None]) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    ATTACKS[attack](at)
    at.marker.unlink(missing_ok=True)

    step(at)

    assert not at.marker.exists()


def test_a_submodule_path_stays_as_recorded_when_the_host_commits(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    recorded = _git(at.repo, "rev-parse", "agent/s1:vendor")
    at.nested_repository("vendor")

    _commit(at)

    assert _git(at.repo, "rev-parse", "agent/s1:vendor") == recorded
    assert not at.marker.exists()


def test_a_nested_repository_the_index_already_records_is_not_entered(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    at.nested_repository("extra")
    # The first save records the repository, so later commands look for changes inside it.
    _commit(at)
    (at.worktree / "extra" / "f").write_text("c\n")
    at.marker.unlink(missing_ok=True)

    _verify(at)
    drain._run_git(["add", "-A"], at.worktree)

    assert not at.marker.exists()


@pytest.mark.parametrize("name", ["vendor", "extra"])
def test_cleanup_keeps_a_nested_repository_without_running_git_in_it(tmp_path: Path, name: str) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    at.nested_repository(name)

    reason = salvage.held_only_here(at.worktree)

    assert reason is not None
    assert name in reason
    assert not at.marker.exists()


@pytest.mark.parametrize(("contained", "hook_runs"), [(False, True), (True, False)])
def test_repository_commit_hooks_run_only_without_a_container(tmp_path: Path, contained: bool, hook_runs: bool) -> None:
    at = Layout(tmp_path)
    _program(at.repo / ".git" / "hooks" / "pre-commit", at.marker)
    if contained:
        at.give_to_container()

    _commit(at)

    assert at.marker.exists() is hook_runs


def test_a_container_that_was_not_created_leaves_host_git_as_it_was(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    _program(at.repo / ".git" / "hooks" / "pre-commit", at.marker)
    with pytest.raises(container.ContainerError):
        at.give_to_container(succeeds=False)

    _commit(at)

    assert at.marker.exists()


def _wrapped(at: Layout, *command: str) -> subprocess.CompletedProcess[str]:
    args, extra = agent_git(command, at.worktree)
    return subprocess.run(["git", *args], cwd=at.worktree, capture_output=True, text=True, check=False, **extra)


# The commands that look into a submodule to tell whether it changed.
WORKING_TREE_COMMANDS = [
    ("commit", "-m", "nothing staged"),
    ("status", "--porcelain"),
    ("diff", "HEAD"),
    ("add", "-A"),
    ("checkout", "agent/s1"),
    ("stash",),
    ("diff-index", "HEAD"),
    ("diff-files",),
    ("describe", "--always", "--dirty"),
]


@pytest.mark.parametrize("modules", ["ignore-none", "absent"])
@pytest.mark.parametrize("command", WORKING_TREE_COMMANDS, ids=lambda command: command[0])
def test_no_command_runs_a_program_of_a_recorded_nested_repository(
    tmp_path: Path, command: tuple[str, ...], modules: str
) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    at.nested_repository("vendor", recorded=True)
    if modules == "absent":
        (at.worktree / ".gitmodules").unlink()
        _git(at.worktree, "-c", f"core.hooksPath={os.devnull}", "commit", "-qm", "no modules", "--", ".gitmodules")
        at.marker.unlink(missing_ok=True)

    _wrapped(at, *command)

    assert not at.marker.exists()


@pytest.mark.parametrize("command", [("commit", "-m", "c"), ("diff-files",)], ids=lambda command: command[0])
def test_a_pointer_that_climbs_out_of_the_project_git_directory_is_refused(
    tmp_path: Path, command: tuple[str, ...]
) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    at.nested_repository("vendor", recorded=True)
    store = at.worktree / "store"
    (at.worktree / "vendor" / ".git").rename(store)
    (at.worktree / "vendor" / ".git").write_text(f"gitdir: {at.repo}/.git/../.sdd/worktrees/s1/store\n")

    done = _wrapped(at, *command)

    assert done.returncode != 0
    assert not at.marker.exists()


def test_a_submodule_that_the_host_set_up_keeps_working(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q")
    (upstream / "u").write_text("u\n")
    _git(upstream, "add", "u")
    _git(upstream, "commit", "-qm", "u")
    _git(at.worktree, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(upstream), "dep")
    _git(at.worktree, "commit", "-qm", "dep")
    at.give_to_container()
    (at.worktree / "dep" / "u").write_text("changed\n")

    for command in (("status", "--porcelain"), ("diff-files",), ("describe", "--always", "--dirty")):
        done = _wrapped(at, *command)
        assert done.returncode == 0, done.stderr


def test_partial_work_is_not_committed_when_it_could_not_be_staged(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    (at.worktree / "staged.txt").write_text("work\n")
    _git(at.worktree, "add", "staged.txt")
    # ``git add`` refuses a file that is not in the encoding its attribute names.
    (at.worktree / ".gitattributes").write_text("bad.txt working-tree-encoding=UTF-16\n")
    (at.worktree / "bad.txt").write_text("x")
    before = _git(at.repo, "rev-parse", "agent/s1")
    spawner = MagicMock()
    spawner.get_worktree_path.return_value = at.worktree

    with patch.object(agent_lifecycle.logger, "warning") as warned:
        agent_lifecycle._save_partial_work(spawner, MagicMock(id="s1", role="backend"))

    assert _git(at.repo, "rev-parse", "agent/s1") == before
    assert any(
        call.args[0].startswith("git add failed") and "bad.txt" in call.args[2] for call in warned.call_args_list
    )


@pytest.mark.parametrize("checkout", ["separate", "submodule"])
def test_a_project_that_keeps_its_git_directory_elsewhere_is_protected(tmp_path: Path, checkout: str) -> None:
    at = Layout(tmp_path, checkout)
    at.give_to_container()
    at.nested_repository("vendor", recorded=True)

    done = _wrapped(at, "diff-files")

    assert done.returncode != 0
    assert not at.marker.exists()


def test_a_worktree_without_its_registration_gets_no_container(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    (at.repo / ".git" / "worktrees" / "s1" / "gitdir").unlink()

    with pytest.raises(container.ContainerError, match="not registered"):
        at.give_to_container()


def _old_git(at: Layout, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put a ``git`` first on the path that ignores settings given by number, as before 2.31."""
    shim = at.tmp / "old-git" / "git"
    shim.parent.mkdir()
    shim.write_text(f"#!/bin/sh\nunset GIT_CONFIG_COUNT\nexec '{shutil.which('git')}' \"$@\"\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")


def test_a_git_that_fails_the_check_gets_no_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    at = Layout(tmp_path)
    with monkeypatch.context() as patched:
        _old_git(at, patched)
        with pytest.raises(container.ContainerError, match=r"git version .* 2\.31 or later"):
            at.give_to_container()
    assert not (at.repo / ".git" / "worktrees" / "s1" / "bernstein-contained").exists()

    # A failure is not remembered.
    at.give_to_container()

    assert (at.repo / ".git" / "worktrees" / "s1" / "bernstein-contained").exists()


def test_the_check_runs_once_after_it_has_passed(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    at.give_to_container()

    with patch.object(agent_worktree, "_stays_out_of_nested_repositories") as check:
        at.give_to_container()

    check.assert_not_called()


def test_settings_inherited_from_a_parent_git_do_not_undo_the_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    at.nested_repository("vendor", recorded=True)
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.commitGraph'='true'")

    done = _wrapped(at, "diff-files")

    assert done.returncode != 0
    assert not at.marker.exists()


def test_an_empty_mark_is_written_again(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    (at.repo / ".git" / "worktrees" / "s1" / "bernstein-contained").write_text("")

    at.give_to_container()

    done = _wrapped(at, "status", "--porcelain")
    assert done.returncode == 0, done.stderr


def _mounts(args: list[str]) -> list[str]:
    return [args[i + 1] for i, value in enumerate(args) if value == "--volume"]


def _create_args(workspace: Path) -> list[str]:
    return container._build_create_args(container.ContainerConfig(), "s1", workspace, {}, "docker")


def test_the_pointer_file_of_a_worktree_is_mounted_read_only(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    root = at.worktree.resolve()

    assert _mounts(_create_args(at.worktree)) == [f"{root}:/workspace:rw", f"{root}/.git:/workspace/.git:ro"]


@pytest.mark.parametrize("has_directory", [True, False])
def test_a_workspace_without_a_pointer_file_is_mounted_as_before(tmp_path: Path, has_directory: bool) -> None:
    if has_directory:
        (tmp_path / ".git").mkdir()

    assert _mounts(_create_args(tmp_path)) == [f"{tmp_path.resolve()}:/workspace:rw"]


def test_the_setup_container_gets_the_same_read_only_pointer(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    config = container.ContainerConfig()
    with patch.object(container, "_resolve_runtime_cmd", return_value="docker"):
        manager = container.ContainerManager(config, at.repo)
    answer = MagicMock(returncode=0, stdout="", stderr="")

    with _runtime_only(answer) as run:
        assert manager.run_phase1_setup("s1", ["true"], workspace_override=at.worktree)

    assert f"{at.worktree.resolve()}/.git:/workspace/.git:ro" in _mounts(run.call_args.args[0])
