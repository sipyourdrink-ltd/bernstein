"""Commits an agent makes in its sandbox are merged like any other agent's (#8550).

The agent runs through the real spawner and the real completion processing. Only
the container is faked: a session whose "container" is a local clone, so the
bundle, the fetch and the merge are all real git.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from bernstein.core.models import AgentSession, ModelConfig, OrchestratorConfig

from bernstein.core.agents import spawner_core
from bernstein.core.sandbox import WorkspaceManifest
from bernstein.core.sandbox.backend import ExecResult
from tests.unit.test_batch_agent_reap_worktree import _closed, _git, _merged
from tests.unit.test_batch_agent_unchanged import _TypedServer
from tests.unit.test_orchestrator import _build_orchestrator, _mock_adapter
from tests.unit.test_spawner_sandbox_session import _FakeAdapter, _FakeSession

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from bernstein.core.orchestration.orchestrator import Orchestrator

_SID = "backend-sandboxed"
_OWN = f"agent/{_SID}"


@pytest.fixture(autouse=True)
def _quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")


class _Container(_FakeSession):
    """A sandbox session whose clone is a local directory.

    The first command that is not git is the agent: it runs *work* in the clone.
    """

    def __init__(self, clone: Path, scratch: Path, work: Callable[[Path], None]) -> None:
        super().__init__(backend_name="docker", root=clone)
        self.clone = clone
        self.scratch = scratch
        self.work = work
        self.hang = False
        self.broken_bundle = False

    async def exec(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        del cwd, env, timeout, stdin
        if cmd[0] != "git":
            self.work(self.clone)
            if self.hang:
                await asyncio.Event().wait()
            return ExecResult(exit_code=0, stdout=b"", stderr=b"", duration_seconds=0.0)
        argv = [str(self.scratch / Path(arg).name) if arg.startswith("/tmp/") else arg for arg in cmd]
        done = subprocess.run(argv, cwd=self.clone, capture_output=True, check=False)
        return ExecResult(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr, duration_seconds=0.0)

    async def read(self, path: str) -> bytes:
        if self.broken_bundle:
            return b"not a bundle"
        return (self.scratch / Path(path).name).read_bytes()


class _Backend:
    name = "docker"
    capabilities: frozenset[object] = frozenset()

    def __init__(self, repo: Path, tmp: Path, work: Callable[[Path], None], **quirks: bool) -> None:
        self.repo, self.tmp, self.work, self.quirks = repo, tmp, work, quirks

    async def create(self, manifest: object, options: dict[str, object] | None = None) -> _Container:
        clone = self.tmp / "container"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], check=True, capture_output=True)
        _git(clone, "config", "user.email", "agent@example.com")
        _git(clone, "config", "user.name", "Agent")
        _git(clone, "config", "commit.gpgsign", "false")
        (self.tmp / "bundles").mkdir()
        container = _Container(clone, self.tmp / "bundles", self.work)
        for name, value in self.quirks.items():
            setattr(container, name, value)
        return container

    async def destroy(self, session: object) -> None:
        return None


def _add(clone: Path, name: str, text: str = "work\n") -> None:
    (clone / name).write_text(text, encoding="utf-8")
    _git(clone, "add", name)
    _git(clone, "commit", "-q", "-m", f"add {name}")


def _run(
    tmp_path: Path, work: Callable[[Path], None], *, status: str = "done", **quirks: bool
) -> tuple[Orchestrator, Path, _TypedServer]:
    """Spawn one sandboxed agent that does *work*, and wait until it has."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / ".gitignore").write_text(".sdd/\ntemplates/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "seed")
    _git(repo, "checkout", "-q", "-b", "run")

    server = _TypedServer({"T-1": {}})
    server.statuses["T-1"] = status
    config = OrchestratorConfig(server_url="http://testserver", merge_strategy="direct")
    orch = _build_orchestrator(repo, httpx.MockTransport(server.handler), adapter=_mock_adapter(), config=config)
    spawner = orch._spawner
    worktree = spawner._worktree_mgr.create(_SID)  # type: ignore[union-attr]
    spawner._worktree_paths[_SID] = worktree
    spawner._worktree_roots[_SID] = repo.resolve()
    spawner._sandbox_backend = _Backend(repo, tmp_path, work, **quirks)  # type: ignore[assignment]
    spawner._sandbox_manifest_factory = lambda: WorkspaceManifest(root="/workspace")

    session = AgentSession(id=_SID, role="backend", task_ids=["T-1"], status="working", spawn_ts=time.time())
    spawner._spawn_via_sandbox_session(
        session_id=_SID,
        prompt="do the thing",
        spawn_cwd=worktree,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=session,
        adapter=_FakeAdapter(),
    )
    orch._agents[_SID] = session
    orch._task_to_session["T-1"] = _SID
    if not quirks.get("hang"):
        spawner._sandbox_exec_handles[_SID].future.result(timeout=30)
    return orch, repo, server


def test_the_commits_of_a_sandboxed_agent_are_merged(tmp_path: Path) -> None:
    orch, repo, server = _run(tmp_path, lambda clone: _add(clone, "work.txt"))

    result = orch.tick()

    assert result.verified == ["T-1"]
    assert "work.txt" in _merged(repo)
    assert not any("/fail" in write for write in server.writes)


def test_completion_reported_while_the_command_still_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spawner_core, "_COMPLETION_EXIT_GRACE_S", 0.5)
    orch, repo, server = _run(tmp_path, lambda clone: _add(clone, "work.txt"), hang=True)

    assert orch.tick().verified == ["T-1"]
    assert "work.txt" in _merged(repo)
    assert _closed(server) == ["/tasks/T-1/close {}"]


def test_an_agent_that_committed_nothing_is_not_done(tmp_path: Path) -> None:
    orch, repo, server = _run(tmp_path, lambda clone: None)

    result = orch.tick()

    assert result.verified == []
    assert _closed(server) == []
    assert any("no commits from its sandbox" in write for write in server.writes)
    assert _merged(repo) == {".gitignore"}


def test_of_several_branches_the_one_holding_every_commit_is_merged(tmp_path: Path) -> None:
    def work(clone: Path) -> None:
        _git(clone, "checkout", "-q", "-b", "scratch")
        _add(clone, "scratch.txt")
        _git(clone, "checkout", "-q", "-b", "feature")
        _add(clone, "feature.txt")
        _git(clone, "checkout", "-q", "scratch")

    orch, repo, _server = _run(tmp_path, work)

    assert orch.tick().verified == ["T-1"]
    assert _merged(repo) == {".gitignore", "scratch.txt", "feature.txt"}


@pytest.mark.parametrize("first", [_OWN, "side"], ids=["task-branch", "other-branch"])
def test_a_branch_left_behind_keeps_the_task_not_done(tmp_path: Path, first: str) -> None:
    def work(clone: Path) -> None:
        _git(clone, "checkout", "-q", "-b", first)
        _add(clone, "first.txt")
        _git(clone, "checkout", "-q", "run")
        _add(clone, "second.txt")

    orch, repo, server = _run(tmp_path, work)

    assert orch.tick().verified == []
    assert _closed(server) == []
    assert _merged(repo) == {".gitignore"}
    assert _git(repo, "rev-parse", f"refs/remotes/sandbox/{_SID}/{first}")


def test_commits_on_branches_none_of_which_is_the_agents_wait(tmp_path: Path) -> None:
    def work(clone: Path) -> None:
        for name in ("one", "two"):
            _git(clone, "checkout", "-q", "-b", name, "run")
            _add(clone, f"{name}.txt")
        _git(clone, "checkout", "-q", "run")

    orch, repo, server = _run(tmp_path, work)

    result = orch.tick()

    assert result.verified == []
    assert _closed(server) == []
    assert _merged(repo) == {".gitignore"}
    (_task_id, signals), *_ = result.verification_failures
    assert f"refs/remotes/sandbox/{_SID}/one" in signals[0]
    assert f"refs/remotes/sandbox/{_SID}/two" in signals[0]
    assert _git(repo, "rev-parse", f"refs/remotes/sandbox/{_SID}/one")


def test_commits_on_a_detached_head_are_merged(tmp_path: Path) -> None:
    def work(clone: Path) -> None:
        _git(clone, "checkout", "-q", "--detach")
        _add(clone, "detached.txt")

    orch, repo, _server = _run(tmp_path, work)

    assert orch.tick().verified == ["T-1"]
    assert "detached.txt" in _merged(repo)


@pytest.mark.parametrize("hang", [False, True], ids=["command-ended", "command-running"])
def test_a_conflict_leaves_the_task_not_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hang: bool) -> None:
    monkeypatch.setattr(spawner_core, "_COMPLETION_EXIT_GRACE_S", 0.5)
    orch, repo, server = _run(tmp_path, lambda clone: _add(clone, "both.txt", "sandbox\n"), hang=hang)
    if hang:
        deadline = time.monotonic() + 10
        while not (tmp_path / "container" / "both.txt").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    _add(repo, "both.txt", "run\n")

    result = orch.tick()

    assert _closed(server) == []
    assert (repo / "both.txt").read_text(encoding="utf-8") == "run\n"
    assert _git(repo, "show", f"refs/remotes/sandbox/{_SID}/run:both.txt") == "sandbox"
    if hang:
        # The same handling as for a worktree agent: a task to resolve it.
        assert any(write.startswith("/tasks ") and "both.txt" in write for write in server.writes)
    else:
        assert result.verified == []


def test_a_failed_fetch_leaves_the_task_not_done(tmp_path: Path) -> None:
    orch, repo, server = _run(tmp_path, lambda clone: _add(clone, "work.txt"), broken_bundle=True)

    result = orch.tick()

    assert result.verified == []
    assert _closed(server) == []
    assert _merged(repo) == {".gitignore"}
    (_task_id, signals), *_ = result.verification_failures
    assert "were not retrieved" in signals[0]


def test_a_dead_agent_whose_commits_were_not_retrieved_is_retried(tmp_path: Path) -> None:
    orch, repo, server = _run(tmp_path, lambda clone: _add(clone, "work.txt"), status="claimed", broken_bundle=True)

    orch.tick()

    assert _closed(server) == []
    assert not any("/complete" in write for write in server.writes)
    assert any("work is not merged" in write for write in server.writes)
    assert _merged(repo) == {".gitignore"}
