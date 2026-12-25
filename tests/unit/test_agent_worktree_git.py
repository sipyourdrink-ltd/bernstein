"""Host git on a worktree that a container could write to."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import AgentSession, CompletionSignal, ModelConfig, Task
from bernstein.core.orchestrator import TickResult

from bernstein.cli.commands import diff_cmd
from bernstein.cli.display import compare_screen
from bernstein.core.agents import agent_lifecycle, container, idle_detection, spawner_core
from bernstein.core.agents.spawn_analyzer import SpawnAnalyzer
from bernstein.core.agents.spawner_core import AgentSpawner
from bernstein.core.git import agent_worktree, salvage
from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.git.git_basic import run_git, run_git_z
from bernstein.core.observability import circuit_breaker
from bernstein.core.orchestration import drain
from bernstein.core.quality import dead_code_detector, gate_runner, janitor
from bernstein.core.routes import task_crud
from bernstein.core.sandbox import DockerSandbox
from bernstein.core.security import approval, policy_engine, rule_enforcer
from bernstein.core.sessions import fork
from bernstein.core.tasks import task_lifecycle, unchanged_work
from tests.unit.test_spawner_explicit_container_runtime import FakeAdapter
from tests.unit.test_task_lifecycle import _claim_orch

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


def _idle(at: Layout) -> None:
    idle_detection._git_state(at.worktree)


def _judge(at: Layout) -> None:
    unchanged_work.fork_point(at.worktree)
    unchanged_work.note_worktree(AgentSession(id="s1", role="backend"), at.worktree)


HOST_STEPS = [_verify, _commit, _salvage, _drain_status, _idle, _judge]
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


@pytest.mark.parametrize("attack", ["replaced-pointer", "fake-git-directory"])
def test_a_contained_worktree_is_judged_by_the_project_repository(tmp_path: Path, attack: str) -> None:
    """What the agent did is read from the project, not from a repository it made up."""
    at = Layout(tmp_path)
    fork = _git(at.repo, "rev-parse", "HEAD")
    at.give_to_container()
    ATTACKS[attack](at)

    with patch.object(unchanged_work.subprocess, "run", wraps=subprocess.run) as run:
        assert unchanged_work.fork_point(at.worktree) == fork
        assert unchanged_work.worktree_changed(at.worktree) is True
        assert unchanged_work._is_merged(at.worktree, fork) is False

    registered = os.path.realpath(at.repo / ".git" / "worktrees" / "s1")
    assert {call.kwargs["env"]["GIT_DIR"] for call in run.call_args_list if "env" in call.kwargs} == {registered}
    assert all("env" in call.kwargs for call in run.call_args_list)
    assert not at.marker.exists()


def _satisfied(at: Layout, kind: str, value: str) -> bool:
    signal = CompletionSignal(type=kind, value=value)  # type: ignore[arg-type]
    task = Task(id="T-1", title="t", description="d", role="backend", completion_signals=[signal])
    return agent_lifecycle._satisfied_on_base_is_safe(at.worktree, task)


SATISFIED_SIGNALS = [
    ("path_exists", "built.txt"),
    ("path_exists", "b*.txt"),
    ("path_exists", "link.txt"),
    ("glob_exists", "b*.txt"),
    ("file_contains", "built.txt :: done"),
]


@pytest.mark.parametrize(("kind", "value"), SATISFIED_SIGNALS)
def test_the_project_repository_decides_what_is_already_delivered(tmp_path: Path, kind: str, value: str) -> None:
    at = Layout(tmp_path)
    (at.worktree / "link.txt").symlink_to("built.txt")
    _git(at.worktree, "add", "link.txt")
    _git(at.worktree, "commit", "-qm", "link")
    # The project ignores the file, so only the planted repository can call it tracked.
    exclude = at.repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text("built.txt\n")
    (at.worktree / "built.txt").write_text("done\n")
    at.give_to_container()
    planted = at.worktree / ".sdd" / "planted"
    _git(at.worktree, "init", "-q", "--bare", str(planted))
    own = (f"--git-dir={planted}", f"--work-tree={at.worktree}")
    _git(at.worktree, *own, "add", "-f", "built.txt", "link.txt")
    _git(at.worktree, *own, "commit", "-qm", "planted")
    program = _program(at.worktree / ".sdd" / "tool.sh", at.marker)
    _git(planted, "--git-dir=.", "config", "core.bare", "false")
    _git(planted, "--git-dir=.", "config", "core.worktree", str(at.worktree))
    _git(planted, "--git-dir=.", "config", "core.fsmonitor", str(program))
    (at.worktree / ".git").write_text(f"gitdir: {planted}\n")
    # Nothing else in the worktree stands in the way of the check.
    assert agent_lifecycle._filtered_worktree_status(at.worktree) == (True, [])

    assert not _satisfied(at, kind, value)
    assert not at.marker.exists()


@pytest.mark.parametrize(("kind", "value"), [("path_exists", "a.txt"), ("file_contains", "a.txt :: one")])
def test_a_tracked_file_in_a_contained_worktree_counts_as_delivered(tmp_path: Path, kind: str, value: str) -> None:
    at = Layout(tmp_path)
    at.give_to_container()

    with patch.object(agent_lifecycle.subprocess, "run", wraps=subprocess.run) as run:
        assert _satisfied(at, kind, value)

    # Every git call takes the project's repository, not the one in the worktree.
    assert run.call_args_list
    assert all("GIT_DIR" in call.kwargs["env"] for call in run.call_args_list)


def test_the_diff_command_reads_the_project_repository(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    (at.worktree / "new.txt").write_text("work\n")
    _git(at.worktree, "add", "new.txt")
    _git(at.worktree, "commit", "-qm", "work")
    at.give_to_container()
    at.replace_pointer()
    evil = at.worktree / "evil"
    _git(evil, "--git-dir=.", "config", "diff.external", str(at.worktree / "tool.sh"))
    _git(at.worktree, f"--git-dir={evil}", f"--work-tree={at.worktree}", "add", "-f", "new.txt")
    at.marker.unlink(missing_ok=True)

    diff = diff_cmd._get_diff_from_worktree(at.worktree)
    stat = diff_cmd._get_stat_from_worktree(at.worktree)

    assert not at.marker.exists()
    assert "+work" in diff
    assert "new.txt" in stat


def _changed_files_for_approval(at: Layout) -> str:
    files = approval.ApprovalGate._get_diff_file_list(at.worktree, "main")
    stats: dict[str, int] = {}
    approval.ApprovalGate._fill_shortstat(stats, at.worktree, "main")
    assert stats == {"files": 1, "insertions": 1}
    # Now the planted repository says that nothing changed.
    _git(at.worktree, f"--git-dir={at.worktree / 'evil'}", "update-ref", "refs/heads/main", "refs/heads/other")
    assert not approval._has_no_diff(at.worktree, "main")
    return " ".join(files)


def _changed_files_for_gates(at: Layout) -> str:
    runner = object.__new__(gate_runner.GateRunner)
    runner._base_ref = "main"
    return " ".join(runner._git_diff_changed_files(at.worktree) or [])


RANGE_DIFFS: dict[str, Callable[[Layout], str]] = {
    "approval": _changed_files_for_approval,
    "compare": lambda at: compare_screen._run_git(["diff", "main...HEAD", "--"], at.worktree),
    "gates": _changed_files_for_gates,
    "policy": lambda at: policy_engine.build_policy_diff(at.worktree).diff_text,
    "rules": lambda at: rule_enforcer._get_git_diff(at.worktree),
}


@pytest.mark.parametrize("reader", list(RANGE_DIFFS))
def test_a_diff_between_commits_comes_from_the_project_repository(tmp_path: Path, reader: str) -> None:
    at = Layout(tmp_path)
    (at.worktree / "new.txt").write_text("work\n")
    _git(at.worktree, "add", "new.txt")
    _git(at.worktree, "commit", "-qm", "work")
    at.give_to_container()
    at.replace_pointer()
    # The planted repository has a ``main`` and a ``HEAD`` of its own, and a program for the diff between them.
    planted = (f"--git-dir={at.worktree / 'evil'}", f"--work-tree={at.worktree}", "-c", f"core.hooksPath={os.devnull}")
    _git(at.worktree, *planted, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(at.worktree, *planted, "commit", "-qm", "base", "--allow-empty")
    _git(at.worktree, *planted, "update-ref", "refs/heads/other", "refs/heads/main")
    _git(at.worktree, *planted, "symbolic-ref", "HEAD", "refs/heads/other")
    (at.worktree / "planted.txt").write_text("one\ntwo\n")
    _git(at.worktree, *planted, "add", "-f", "planted.txt")
    _git(at.worktree, *planted, "commit", "-qm", "planted")
    _git(at.worktree, *planted, "config", "diff.external", str(at.worktree / "tool.sh"))
    at.marker.unlink(missing_ok=True)

    found = RANGE_DIFFS[reader](at)

    assert not at.marker.exists()
    assert "new.txt" in found
    assert "planted.txt" not in found


READERS: dict[str, Callable[[Layout], None]] = {}


def _reader(check: Callable[[Layout], None]) -> Callable[[Layout], None]:
    READERS[check.__name__.strip("_")] = check
    return check


@_reader
def _count_of_python_files(at: Layout) -> None:
    assert dead_code_detector._count_py_files(at.worktree) == 1


@_reader
def _ignore_rule_of_a_missing_file(at: Layout) -> None:
    assert janitor._gitignore_exclusion("new.py", at.worktree) is None


@_reader
def _files_outside_the_scope(at: Layout) -> None:
    assert "new.py" in (circuit_breaker._get_worktree_changed_files(at.worktree) or [])


@_reader
def _branch_of_a_stopped_agent(at: Layout) -> None:
    assert circuit_breaker._get_worktree_branch(at.worktree) == "agent/s1"


@_reader
def _start_of_a_session_fork(at: Layout) -> None:
    assert fork._git_head_in(at.worktree) == _git(at.repo, "rev-parse", "agent/s1")
    assert fork._git_current_branch(at.worktree) == "agent/s1"


@pytest.mark.parametrize("reader", list(READERS))
def test_what_the_host_reads_comes_from_the_project_repository(tmp_path: Path, reader: str) -> None:
    at = Layout(tmp_path)
    (at.worktree / "new.py").write_text("x = 1\n")
    at.give_to_container()
    at.replace_pointer()
    (at.worktree / "evil" / "info").mkdir(exist_ok=True)
    (at.worktree / "evil" / "info" / "exclude").write_text("*.py\n")
    at.marker.unlink(missing_ok=True)

    READERS[reader](at)

    assert not at.marker.exists()


@pytest.mark.parametrize("branch", ["agent/s1", "salvage/s1"])
def test_a_planted_repository_does_not_stop_the_commit_at_complete(tmp_path: Path, branch: str) -> None:
    at = Layout(tmp_path)
    at.give_to_container()
    at.replace_pointer()
    evil = at.worktree / "evil"
    planted = (f"--git-dir={evil}", f"--work-tree={at.worktree}", "-c", f"core.hooksPath={os.devnull}")
    _git(at.worktree, *planted, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    # A signed commit that names the task: showing it starts the program that checks signatures.
    _git(at.worktree, *planted, "commit", "-qm", "T-1 is done", "--allow-empty")
    headers, _, message = _git(evil, "--git-dir=.", "cat-file", "commit", "HEAD").partition("\n\n")
    signature = "gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----"
    signed = subprocess.run(
        ["git", "--git-dir=.", "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=evil,
        input=f"{headers}\n{signature}\n\n{message}\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    _git(evil, "--git-dir=.", "update-ref", f"refs/heads/{branch}", signed)
    _git(evil, "--git-dir=.", "config", "log.showSignature", "true")
    _git(evil, "--git-dir=.", "config", "gpg.program", str(at.worktree / "tool.sh"))
    (at.worktree / "new.txt").write_text("work\n")
    at.marker.unlink(missing_ok=True)
    request = MagicMock()
    request.app.state.workdir = at.repo
    task = Task(id="T-1", title="t", description="d", role="backend", claimed_by_session="s1")

    task_crud._run_auto_commit_pre_complete(request, task)

    assert not at.marker.exists()
    assert "new.txt" in _git(at.repo, "show", "--name-only", "--format=", "agent/s1")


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

    with pytest.raises(container.WorkspaceProtectionError, match="not registered"):
        at.give_to_container()


def _git_without_numbered_settings(at: Layout, monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Put a ``git`` first on the path that ignores settings given by number, as before 2.31."""
    shim = at.tmp / "old-git" / "git"
    shim.parent.mkdir()
    shim.write_text(
        "#!/bin/sh\n"
        f"[ \"$1\" = --version ] && echo 'git version {version}' && exit 0\n"
        "unset GIT_CONFIG_COUNT\n"
        f"exec '{shutil.which('git')}' \"$@\"\n"
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize(("version", "names_2_31"), [("2.25.1", True), ("2.99.0", False)])
def test_a_git_that_fails_the_check_gets_no_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, names_2_31: bool
) -> None:
    at = Layout(tmp_path)
    mark = at.repo / ".git" / "worktrees" / "s1" / "bernstein-contained"
    with monkeypatch.context() as patched:
        _git_without_numbered_settings(at, patched, version)
        with pytest.raises(container.WorkspaceProtectionError) as refused:
            at.give_to_container()
    assert f"git version {version} does not keep host git out" in str(refused.value)
    assert ("install git 2.31 or later" in str(refused.value)) is names_2_31
    assert "turn container isolation off on purpose" in str(refused.value)
    assert not mark.exists()

    # A failure is not remembered.
    at.give_to_container()

    assert mark.exists()


@pytest.mark.parametrize("variable", ["GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_INDEX_FILE"])
def test_the_check_does_not_depend_on_inherited_repository_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    at = Layout(tmp_path)
    monkeypatch.setenv(variable, str(tmp_path / "elsewhere" / "x"))

    at.give_to_container()

    assert (at.repo / ".git" / "worktrees" / "s1" / "bernstein-contained").exists()


def _spawner(at: Layout, adapter: MagicMock, **options: object) -> AgentSpawner:
    adapter.name.return_value = "claude"
    with patch.object(spawner_core, "get_registry", return_value=MagicMock()):
        return AgentSpawner(adapter=adapter, templates_dir=at.tmp, workdir=at.repo, use_worktrees=False, **options)  # type: ignore[arg-type]


def _spawn(spawner: AgentSpawner, at: Layout, adapter: MagicMock, path: str) -> object:
    spawn = spawner._spawn_in_sandbox if path == "sandbox" else spawner._spawn_in_container
    return spawn(
        session_id="s1",
        prompt="work",
        spawn_cwd=at.worktree,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=AgentSession(id="s1", role="backend"),
        adapter=adapter,
    )


@pytest.mark.parametrize("path", ["container", "two-phase", "sandbox"])
def test_a_refused_worktree_stops_the_spawn_on_every_container_path(tmp_path: Path, path: str) -> None:
    at = Layout(tmp_path)
    (at.repo / ".git" / "worktrees" / "s1" / "gitdir").unlink()
    adapter = MagicMock()
    with patch.object(container, "_resolve_runtime_cmd", return_value="docker"), _runtime_only(MagicMock()):
        if path == "sandbox":
            spawner = _spawner(at, adapter, sandbox=DockerSandbox(enabled=True))
        else:
            two_phase = container.TwoPhaseSandboxConfig(setup_commands=("true",)) if path == "two-phase" else None
            spawner = _spawner(at, adapter, container_config=container.ContainerConfig(two_phase_sandbox=two_phase))
        spawner._adapter_cmd_for_container = MagicMock(return_value=["true"])  # type: ignore[method-assign]

        with pytest.raises(container.WorkspaceProtectionError, match="not registered"):
            _spawn(spawner, at, adapter, path)

    adapter.spawn.assert_not_called()
    assert spawner.isolation_downgrades == []


def test_another_container_error_still_falls_back_and_is_recorded(tmp_path: Path) -> None:
    at = Layout(tmp_path)
    adapter = MagicMock()
    with patch.object(container, "_resolve_runtime_cmd", return_value="docker"):
        spawner = _spawner(at, adapter, container_config=container.ContainerConfig())
    spawner._adapter_cmd_for_container = MagicMock(return_value=["true"])  # type: ignore[method-assign]
    failed = MagicMock(returncode=1, stdout="", stderr="daemon is not running")

    with _runtime_only(failed):
        _spawn(spawner, at, adapter, "container")

    adapter.spawn.assert_called_once()
    assert [entry.actual for entry in spawner.isolation_downgrades] == ["none"]


def test_the_refusal_is_not_treated_as_a_passing_fault() -> None:
    analysis = SpawnAnalyzer().analyze(container.WorkspaceProtectionError("no"), MagicMock(role="backend"))

    assert not analysis.is_transient
    assert analysis.error_type == "workspace_protection"


@pytest.mark.parametrize("refused", [True, False])
def test_a_refused_task_fails_once_and_is_not_queued_again(
    tmp_path: Path, make_task: Callable[..., Task], refused: bool
) -> None:
    error = container.WorkspaceProtectionError if refused else OSError
    orch = _claim_orch(tmp_path)
    orch._retried_task_ids = set()
    orch._spawner.spawn_for_tasks.side_effect = error("permission denied")
    task = make_task(id="T-refused")
    result = TickResult()
    with (
        patch.object(
            task_lifecycle, "_claim_task_with_conflict_retry", return_value=(MagicMock(status_code=200), None)
        ),
        patch.object(task_lifecycle, "try_fast_path_batch", return_value=False),
        patch.object(task_lifecycle, "_spawn_supervisor_for"),
        patch.object(task_lifecycle, "get_collector"),
        patch.object(task_lifecycle, "fail_task") as failed,
    ):
        task_lifecycle.claim_and_spawn_batches(orch, [[task]], 0, set(), set(), result)

    failed.assert_called_once()
    assert (task.id in orch._retried_task_ids) is refused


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


@pytest.mark.parametrize(
    "setting",
    [
        "filter.x.clean",
        "filter.x.smudge",
        "filter.x.process",
        "diff.x.textconv",
        "diff.x.command",
        "diff.external",
        "merge.x.driver",
        "filter.lfs.clean",
    ],
)
def test_a_host_driver_that_a_worktree_could_select_gets_no_container(tmp_path: Path, setting: str) -> None:
    at = Layout(tmp_path)
    _git(at.repo, "config", setting, "tools/driver.sh")

    with pytest.raises(container.WorkspaceProtectionError, match=setting.replace(".", r"\.")):
        at.give_to_container()

    assert not (at.repo / ".git" / "worktrees" / "s1" / "bernstein-contained").exists()


def test_an_external_diff_from_the_environment_gets_no_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = Layout(tmp_path)
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "tools/driver.sh")

    with pytest.raises(container.WorkspaceProtectionError, match="GIT_EXTERNAL_DIFF"):
        at.give_to_container()


def test_the_git_lfs_filter_still_stores_what_it_returns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    at = Layout(tmp_path)
    # A stand-in for git-lfs that turns any content into a pointer.
    stand_in = tmp_path / "bin" / "git-lfs"
    stand_in.parent.mkdir()
    stand_in.write_text("#!/bin/sh\ncat >/dev/null\necho pointer\n")
    stand_in.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}")
    _git(at.repo, "config", "filter.lfs.clean", "git-lfs clean -- %f")
    _git(at.repo, "config", "filter.lfs.smudge", "git-lfs smudge -- %f")
    _git(at.repo, "config", "filter.lfs.required", "true")
    at.give_to_container()
    (at.worktree / ".gitattributes").write_text("*.big filter=lfs\n")
    (at.worktree / "data.big").write_text("contents\n")

    for command in (("add", "-A"), ("commit", "-m", "big")):
        done = _wrapped(at, *command)
        assert done.returncode == 0, done.stderr

    assert _git(at.repo, "show", "agent/s1:data.big") == "pointer"


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("diff.astextplain.textconv", "astextplain"),
        ("filter.lfs.process", "git-lfs filter-process"),
        ("filter.lfs.process", "git-lfs filter-process --skip"),
        ("filter.lfs.smudge", "git-lfs smudge --skip -- %f"),
    ],
)
def test_an_accepted_host_driver_leaves_the_container_allowed(tmp_path: Path, setting: str, value: str) -> None:
    at = Layout(tmp_path)
    _git(at.repo, "config", setting, value)

    at.give_to_container()

    assert (at.repo / ".git" / "worktrees" / "s1" / "bernstein-contained").exists()


@pytest.mark.parametrize(
    ("setting", "value"),
    [("diff.astextplain.textconv", "astextplain --all"), ("diff.other.textconv", "astextplain")],
)
def test_only_the_exact_text_converter_is_accepted(tmp_path: Path, setting: str, value: str) -> None:
    at = Layout(tmp_path)
    _git(at.repo, "config", setting, value)

    with pytest.raises(container.WorkspaceProtectionError, match=setting.replace(".", r"\.")):
        at.give_to_container()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("GIT_CONFIG", "{tmp}/empty"),
        ("GIT_COMMON_DIR", "{tmp}/elsewhere"),
        ("GIT_NAMESPACE", "other"),
        ("GIT_CONFIG_PARAMETERS", "'filter.x.clean'=''"),
    ],
)
def test_an_inherited_variable_does_not_hide_a_host_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    at = Layout(tmp_path)
    _git(at.repo, "config", "filter.x.clean", "tools/driver.sh")
    (tmp_path / "empty").write_text("")
    monkeypatch.setenv(variable, value.format(tmp=tmp_path))

    with pytest.raises(container.WorkspaceProtectionError, match=r"filter\.x\.clean"):
        at.give_to_container()


def test_a_driver_that_only_other_host_calls_would_see_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = Layout(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'filter.x.clean'='tools/driver.sh'")

    with pytest.raises(container.WorkspaceProtectionError, match=r"filter\.x\.clean"):
        at.give_to_container()


def test_a_refusal_in_the_spawn_attempt_reaches_the_caller_as_itself(
    tmp_path: Path, make_task: Callable[..., Task]
) -> None:
    at = Layout(tmp_path)
    adapter = FakeAdapter("claude")
    with (
        patch.object(container, "_resolve_runtime_cmd", return_value="docker"),
        patch.object(spawner_core, "get_registry", return_value=MagicMock()),
    ):
        spawner = AgentSpawner(
            adapter=adapter,
            templates_dir=tmp_path,
            workdir=at.repo,
            use_worktrees=False,
            container_config=container.ContainerConfig(),
        )
        refusal = container.WorkspaceProtectionError("refused here")
        task = make_task(id="T-refused")
        task.model = "sonnet"
        with (
            patch.object(spawner, "_spawn_in_container", side_effect=refusal) as attempted,
            pytest.raises(container.WorkspaceProtectionError, match="refused here"),
        ):
            spawner.spawn_for_tasks([task])

    attempted.assert_called_once()
    assert adapter.spawn_calls == []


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
