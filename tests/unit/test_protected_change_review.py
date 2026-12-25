"""A change to protected files lands only after a person approves it.

The project rules, the run configuration and the CI workflows decide how later
work is checked. These tests drive every path that lands agent work against
real repositories and worktrees: the approval step, the merge of a recycled or
dead agent, the pull request, the drain and the evolve push.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from bernstein.core.models import AgentSession, ModelConfig, OrchestratorConfig, Task
from bernstein.core.orchestrator import Orchestrator
from bernstein.core.spawner import AgentSpawner
from click.testing import CliRunner

from bernstein.cli.commands.pending_cmd import pending
from bernstein.core.approval.models import local_shell_principal
from bernstein.core.git.git_basic import GitResult
from bernstein.core.git.git_pr import merge_with_conflict_detection
from bernstein.core.git.worktree import WorktreeManager
from bernstein.core.orchestration.approval_gate import record_decision
from bernstein.core.orchestration.drain import DrainCoordinator
from bernstein.core.orchestration.orchestrator_evolve import evolve_auto_commit
from bernstein.core.security.guardrails import check_immune_paths
from bernstein.core.tasks.task_lifecycle import _evaluate_approval_gate

RULES = ".bernstein/rules.yaml"
WORKFLOW = ".github/workflows/ci.yml"
RUN_CONFIG = ".mcp.json"
TASK = {"id": "T-1", "title": "Tidy up", "description": "Do the work.", "role": "backend", "status": "done"}

Change = Callable[[Path], object]


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8")
    return done.stdout.strip()


def _repo(path: Path) -> Path:
    """Create a repository whose rules are on and whose CI file is still outside ``.github/``."""
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    (path / RULES).parent.mkdir()
    (path / RULES).write_text("version: 1\nenabled: true\nrules: []\n", encoding="utf-8")
    (path / "ci.yml").write_text("on: push\njobs: {}\n", encoding="utf-8")
    (path / RUN_CONFIG).write_text('{"mcpServers": {}}\n', encoding="utf-8")
    (path / ".gitignore").write_text(".sdd/\ntemplates/\n", encoding="utf-8")
    _commit(path, "seed")
    return path


def _commit(tree: Path, message: str = "work") -> str:
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", message)
    return _git(tree, "rev-parse", "HEAD")


def _with_origin(repo: Path) -> Path:
    origin = repo.with_name("origin.git")
    _git(repo, "init", "-q", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "main")
    return origin


def turn_rules_off(tree: Path) -> None:
    (tree / RULES).write_text("version: 1\nenabled: false\nrules: []\n", encoding="utf-8")


def move_rules_away(tree: Path) -> None:
    _git(tree, "mv", RULES, "rules.yaml")


def move_file_into_workflows(tree: Path) -> None:
    (tree / WORKFLOW).parent.mkdir(parents=True)
    _git(tree, "mv", "ci.yml", WORKFLOW)


def add_workflow_in_other_letter_case(tree: Path) -> None:
    (tree / ".GitHub").mkdir()
    (tree / ".GitHub" / "ci.yml").write_text("on: push\n", encoding="utf-8")


def add_workflow_with_non_ascii_name(tree: Path) -> None:
    (tree / WORKFLOW).parent.mkdir(parents=True)
    (tree / ".github" / "workflows" / "prüfen.yml").write_text("on: push\n", encoding="utf-8")


def add_hook_to_cli_settings(tree: Path) -> None:
    (tree / ".claude").mkdir(exist_ok=True)
    (tree / ".claude" / "settings.json").write_text('{"hooks": {}}\n', encoding="utf-8")


def add_role_template(tree: Path) -> None:
    template = tree / "templates" / "roles" / "backend" / "system_prompt.md"
    template.parent.mkdir(parents=True)
    template.write_text("You are a backend specialist.\n", encoding="utf-8")
    _git(tree, "add", "--force", "templates")


def ordinary_work(tree: Path) -> None:
    (tree / "feature.txt").write_text("done\n", encoding="utf-8")


PROTECTED_CHANGES = pytest.mark.parametrize(
    "change",
    [
        turn_rules_off,
        move_rules_away,
        move_file_into_workflows,
        add_workflow_in_other_letter_case,
        add_workflow_with_non_ascii_name,
        add_hook_to_cli_settings,
        add_role_template,
    ],
)


class _Run:
    """A run whose only agent, A-1, works on task T-1 in a worktree of its own."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **config: Any) -> None:
        self.monkeypatch = monkeypatch
        monkeypatch.setattr("bernstein.core.security.approval._DEFAULT_POLL_INTERVAL_S", 0.01)
        self.repo = _repo(tmp_path / "repo")
        # Agent work is never merged into the default branch.
        _git(self.repo, "checkout", "-q", "-b", "work")
        templates = self.repo / "templates" / "roles"
        templates.mkdir(parents=True)
        adapter = MagicMock()
        adapter.name.return_value = "mock"
        self.spawner = AgentSpawner(adapter, templates, self.repo, default_model="mock-model")
        self.orch = Orchestrator(
            OrchestratorConfig(server_url="http://testserver", **config),
            self.spawner,
            self.repo,
            client=httpx.Client(transport=httpx.MockTransport(self._serve), base_url="http://testserver"),
        )
        self.session = AgentSession(
            id="A-1", role="backend", task_ids=["T-1"], status="working", model_config=ModelConfig("sonnet", "high")
        )
        assert self.spawner._worktree_mgr is not None
        self.tree = self.spawner._worktree_mgr.create("A-1")
        self.spawner._worktree_paths["A-1"] = self.tree
        self.spawner._worktree_roots["A-1"] = self.repo

    @property
    def open_question(self) -> Path:
        return self.repo / ".sdd" / "runtime" / "pending_approvals" / "T-1.json"

    @staticmethod
    def _serve(request: httpx.Request) -> httpx.Response:
        known = request.method == "GET" and request.url.path == "/tasks/T-1"
        return httpx.Response(200, json=TASK) if known else httpx.Response(404, json={})

    @contextmanager
    def person(self, *answers: str, meanwhile: Callable[[], object] | None = None) -> Iterator[list[dict[str, str]]]:
        """Someone who answers the questions in order. Without *answers*, nobody looks before the time is up.

        *meanwhile* happens after the first question is asked and before it is answered.
        Yields the questions.
        """
        self.monkeypatch.setattr("bernstein.core.security.approval._DEFAULT_MAX_WAIT_S", 60.0 if answers else 0.1)
        questions: list[dict[str, str]] = []
        over = threading.Event()

        def look() -> None:
            while not over.wait(0.01):
                try:
                    question = json.loads(self.open_question.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if any(question["nonce"] == seen["nonce"] for seen in questions):
                    continue
                questions.append(question)
                if meanwhile is not None and len(questions) == 1:
                    meanwhile()
                if answers:
                    outcome = answers[len(questions) - 1] if len(questions) <= len(answers) else "rejected"
                    principal = local_shell_principal().to_dict()
                    record_decision(self.repo, "T-1", outcome, source="cli", principal=principal)  # type: ignore[arg-type]

        watcher = threading.Thread(target=look)
        watcher.start()
        try:
            yield questions
        finally:
            over.set()
            watcher.join()

    def finish_task(self) -> bool:
        """Do what the run does with a finished task. Returns whether the agent's work landed."""
        task = Task.from_dict(TASK)
        skip_merge = _evaluate_approval_gate(self.orch, task, self.session, None, janitor_passed=True)
        self.spawner.reap_completed_agent(self.session, skip_merge=skip_merge)
        return self.landed()

    def landed(self) -> bool:
        return _git(self.repo, "rev-list", "--count", "work") != "1"


@pytest.fixture
def auto_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Run:
    """A run in the mode that asks nobody about ordinary work."""
    return _Run(tmp_path, monkeypatch, approval="auto", merge_strategy="direct")


@PROTECTED_CHANGES
def test_nothing_lands_until_a_person_answers(auto_run: _Run, change: Change) -> None:
    change(auto_run.tree)
    _commit(auto_run.tree)

    with auto_run.person():
        assert not auto_run.finish_task()

    # Nothing listens for a late answer, so nothing may ask for one.
    assert not auto_run.open_question.exists()


@pytest.mark.parametrize(("answer", "lands"), [("approved", True), ("rejected", False)])
def test_the_answer_decides(auto_run: _Run, answer: str, lands: bool) -> None:
    turn_rules_off(auto_run.tree)
    commit = _commit(auto_run.tree)

    with auto_run.person(answer) as questions:
        assert auto_run.finish_task() is lands

    (question,) = questions
    assert question["task_title"] == TASK["title"]
    assert question["prompt"] == f"Commit {commit[:12]} changes protected files: {RULES}"
    assert "+enabled: false" in question["diff"]


@pytest.mark.parametrize("command", [("rm",), ("mv",)])
def test_removing_a_run_config_file_is_a_persons_call(auto_run: _Run, command: tuple[str, ...]) -> None:
    """The merge refuses to change such a file, but not to remove it."""
    _git(auto_run.tree, *command, RUN_CONFIG, *(["old.json"] if command == ("mv",) else []))
    _commit(auto_run.tree)

    with auto_run.person("approved") as questions:
        assert auto_run.finish_task()

    assert RUN_CONFIG in questions[0]["prompt"]


def test_nobody_is_asked_about_a_change_the_merge_refuses(auto_run: _Run) -> None:
    """Whatever the answer, the merge would not take it."""
    (auto_run.tree / RUN_CONFIG).write_text('{"mcpServers": {"new": {}}}\n', encoding="utf-8")
    _commit(auto_run.tree)

    with auto_run.person() as questions:
        assert not auto_run.finish_task()

    assert questions == []


def test_the_question_names_every_protected_file(auto_run: _Run) -> None:
    names = [f".github/workflows/[b]publish-the-release-to-the-package-index-{number}.yml" for number in range(9)]
    for name in names:
        (auto_run.tree / name).parent.mkdir(parents=True, exist_ok=True)
        (auto_run.tree / name).write_text("on: push\n", encoding="utf-8")
    _commit(auto_run.tree)

    shown: list[str] = []

    def list_questions() -> None:
        listed = CliRunner().invoke(
            pending, ["--workdir", str(auto_run.repo)], env={"COLUMNS": "80"}, catch_exceptions=False
        )
        shown.append(listed.output)

    with auto_run.person("rejected", meanwhile=list_questions):
        auto_run.finish_task()

    # A narrow terminal breaks a long name over several lines.
    rows = [line.split("│") for line in shown[0].splitlines()]
    column = "".join(row[3].strip() for row in rows if len(row) == 6)
    assert [name for name in names if name not in column] == []


@pytest.mark.parametrize("config", [{"approval": "auto", "merge_strategy": "direct"}, {"approval": "review"}])
def test_an_approved_change_is_asked_about_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, str]
) -> None:
    run = _Run(tmp_path, monkeypatch, **config)
    turn_rules_off(run.tree)
    _commit(run.tree)

    with run.person("approved") as questions:
        assert run.finish_task()

    assert len(questions) == 1


def test_ordinary_work_lands_without_a_question(auto_run: _Run) -> None:
    ordinary_work(auto_run.tree)
    _commit(auto_run.tree)

    with auto_run.person() as questions:
        assert auto_run.finish_task()

    assert questions == []


@pytest.fixture
def unreadable_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    from bernstein.core.git import protected_changes

    real_git = protected_changes.run_git

    def run_git(args: list[str], *rest: Any, **options: Any) -> GitResult:
        return GitResult(128, "", "fatal") if args[0] == "merge-base" else real_git(args, *rest, **options)

    monkeypatch.setattr(protected_changes, "run_git", run_git)


@pytest.mark.usefixtures("unreadable_changes")
def test_a_change_git_cannot_read_is_held(auto_run: _Run) -> None:
    ordinary_work(auto_run.tree)
    _commit(auto_run.tree)

    with auto_run.person() as questions:
        assert not auto_run.finish_task()

    assert questions == []


def test_every_shared_starting_point_counts(tmp_path: Path) -> None:
    """Two branches that merged each other share two starting points, and Git picks either."""
    from bernstein.core.git.protected_changes import changed_files

    repo = _repo(tmp_path / "repo")
    tips: dict[str, str] = {}
    for branch, change in {"one": turn_rules_off, "two": ordinary_work}.items():
        _git(repo, "checkout", "-q", "-b", branch, "main")
        change(repo)
        tips[branch] = _commit(repo)
    for branch, other in {"one": "two", "two": "one"}.items():
        _git(repo, "checkout", "-q", branch)
        _git(repo, "merge", "-q", "--no-edit", tips[other])

    assert set(changed_files(repo, "one", base="two")) == {RULES, "feature.txt"}


def test_work_added_after_the_question_needs_an_answer_of_its_own(auto_run: _Run) -> None:
    turn_rules_off(auto_run.tree)
    _commit(auto_run.tree)

    def add_workflow() -> None:
        move_file_into_workflows(auto_run.tree)
        _commit(auto_run.tree)

    with auto_run.person("approved", "rejected", meanwhile=add_workflow) as questions:
        assert not auto_run.finish_task()

    assert WORKFLOW not in questions[0]["prompt"]
    assert WORKFLOW in questions[1]["prompt"]


def test_a_recycled_or_dead_agent_is_held_too(auto_run: _Run) -> None:
    """Those agents are merged straight from here, with no approval step before."""
    turn_rules_off(auto_run.tree)
    _commit(auto_run.tree)

    with auto_run.person() as questions:
        result = auto_run.spawner.reap_completed_agent(auto_run.session)

    assert len(questions) == 1
    assert not auto_run.landed()
    assert result is not None
    assert not result.success


@PROTECTED_CHANGES
def test_the_merge_itself_refuses_a_change_nobody_approved(auto_run: _Run, change: Change) -> None:
    change(auto_run.tree)
    _commit(auto_run.tree)

    assert not merge_with_conflict_detection(auto_run.repo, "agent/A-1").success
    assert not auto_run.landed()


def test_the_merge_takes_only_the_approved_commit(auto_run: _Run) -> None:
    turn_rules_off(auto_run.tree)
    approved = _commit(auto_run.tree)
    move_file_into_workflows(auto_run.tree)
    later = _commit(auto_run.tree)

    for commit in ("", approved):
        refused = merge_with_conflict_detection(auto_run.repo, "agent/A-1", approved_commit=commit)
        assert not refused.success
        assert not auto_run.landed()
    assert merge_with_conflict_detection(auto_run.repo, "agent/A-1", approved_commit=later).success


@pytest.fixture
def pr_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Run:
    """A run that publishes finished work as a pull request to a local ``origin``."""
    run = _Run(tmp_path, monkeypatch, approval="pr", auto_merge=False)
    _with_origin(run.repo)
    assert run.orch._approval_gate is not None
    run.orch._approval_gate._create_pr_fn = lambda **_: SimpleNamespace(success=True, pr_url="https://pr.test/1")
    return run


def _published(run: _Run) -> str:
    return _git(run.repo, "ls-remote", "origin", "refs/heads/bernstein/task-T-1").split("\t")[0]


@PROTECTED_CHANGES
def test_no_branch_is_published_before_the_answer(pr_run: _Run, change: Change) -> None:
    """A pushed workflow can run at once, so a look at the pull request comes too late."""
    change(pr_run.tree)
    _commit(pr_run.tree)

    with pr_run.person():
        pr_run.finish_task()

    assert _published(pr_run) == ""


def test_the_published_commit_is_the_approved_one(pr_run: _Run) -> None:
    turn_rules_off(pr_run.tree)
    approved = _commit(pr_run.tree)

    def add_workflow() -> None:
        move_file_into_workflows(pr_run.tree)
        _commit(pr_run.tree)

    with pr_run.person("approved", meanwhile=add_workflow) as questions:
        pr_run.finish_task()

    assert len(questions) == 1
    assert _published(pr_run) == approved


def test_a_batch_job_is_asked_about_before_it_is_published(pr_run: _Run) -> None:
    """A provider batch job records the worktree of its work and no repository."""
    del pr_run.spawner._worktree_roots["A-1"]
    turn_rules_off(pr_run.tree)
    _commit(pr_run.tree)

    with pr_run.person() as questions:
        pr_run.finish_task()

    assert len(questions) == 1
    assert _published(pr_run) == ""


def test_a_pull_request_with_run_configuration_is_a_persons_call(pr_run: _Run) -> None:
    """No merge here refuses it, so it would be public before anyone looked."""
    (pr_run.tree / RUN_CONFIG).write_text('{"mcpServers": {"new": {}}}\n', encoding="utf-8")
    _commit(pr_run.tree)

    with pr_run.person() as questions:
        pr_run.finish_task()

    assert len(questions) == 1
    assert _published(pr_run) == ""


@pytest.mark.asyncio
async def test_a_drain_leaves_the_branch_for_a_person(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "repo")
    for branch, change in {"agent/rules": turn_rules_off, "agent/feature": ordinary_work}.items():
        _git(repo, "checkout", "-q", "-b", branch, "main")
        change(repo)
        _commit(repo)
    _git(repo, "checkout", "-q", "main")
    taken: list[str] = []

    async def merge_agent(*, branches: list[str], **_: Any) -> list[Any]:
        taken.extend(branches)
        return []

    monkeypatch.setattr("bernstein.core.orchestration.drain_merge.run_merge_agent", merge_agent)
    drain = DrainCoordinator(repo)
    drain._branches_ahead = ["agent/rules", "agent/feature"]

    await drain._phase_merge()

    assert taken == ["agent/feature"]
    (left,) = drain._merges
    assert (left.branch, left.action) == ("agent/rules", "skipped")
    assert RULES in left.reason


def test_evolve_pushes_no_protected_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "repo")
    _with_origin(repo)
    real_run = subprocess.run

    def run(cmd: list[str], **kwargs: Any) -> Any:
        # Evolve runs the project's test suite first.
        return SimpleNamespace(returncode=0) if cmd[0] == "uv" else real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    orch = SimpleNamespace(_workdir=repo)

    def pushed() -> str:
        return _git(repo, "ls-remote", "origin", "refs/heads/main").split("\t")[0]

    ordinary_work(repo)
    assert evolve_auto_commit(orch)
    good = pushed()
    assert good == _git(repo, "rev-parse", "HEAD")

    turn_rules_off(repo)
    assert not evolve_auto_commit(orch)
    # The held commit stays on the local branch: later work must not carry it out.
    (repo / "more.txt").write_text("more\n", encoding="utf-8")
    assert not evolve_auto_commit(orch)
    assert pushed() == good


@PROTECTED_CHANGES
def test_the_guardrail_reports_the_change(tmp_path: Path, change: Change) -> None:
    repo = _repo(tmp_path / "repo")
    change(repo)
    _commit(repo)

    (decision,) = check_immune_paths(_git(repo, "diff", "--find-renames", "HEAD~1", "HEAD"))

    assert decision.type.value == "immune"


def _cleanup_pushes(tmp_path: Path, name: str, *, committed: bool) -> bool:
    """Leave *name* and an unfinished file in a worktree, clean up, and return whether the work was pushed."""
    repo = _repo(tmp_path / "repo")
    origin = _with_origin(repo)
    worktrees = WorktreeManager(repo)
    tree = worktrees.create("s1")
    (tree / name).parent.mkdir(parents=True, exist_ok=True)
    (tree / name).write_text("on: push\n", encoding="utf-8")
    if committed:
        _commit(tree)
    (tree / "unfinished.txt").write_text("left over\n", encoding="utf-8")

    worktrees.cleanup("s1")

    assert {name, "unfinished.txt"} <= set(_git(repo, "ls-tree", "-r", "--name-only", "salvage/s1").split())
    return bool(_git(origin, "branch", "--list", "salvage/s1"))


@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize(("name", "pushed"), [("notes.md", True), (WORKFLOW, False)])
def test_cleanup_does_not_push_protected_files(tmp_path: Path, name: str, pushed: bool, committed: bool) -> None:
    assert _cleanup_pushes(tmp_path, name, committed=committed) is pushed


@pytest.mark.usefixtures("unreadable_changes")
def test_cleanup_does_not_push_work_git_cannot_compare(tmp_path: Path) -> None:
    assert not _cleanup_pushes(tmp_path, "notes.md", committed=True)
