"""Git hygiene must preserve the repository-wide stash stack (#8485)."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from bernstein.cli.commands.maintenance_cmd import cleanup_cmd
from bernstein.core.git.git_hygiene import run_hygiene
from bernstein.core.orchestration import bootstrap, orchestrator_cleanup


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "tracked").write_text("base\n")
    _git(repo, "add", "tracked")
    _git(repo, "commit", "-m", "base")

    for label in ("first", "second"):
        (repo / "tracked").write_text(f"{label} staged\n")
        _git(repo, "add", "tracked")
        (repo / "tracked").write_text(f"{label} unstaged\n")
        (repo / "untracked").write_text(f"{label} untracked\n")
        _git(repo, "stash", "push", "--include-untracked", "-m", label)

    (repo / "tracked").write_text("current staged\n")
    _git(repo, "add", "tracked")
    (repo / "tracked").write_text("current unstaged\n")
    (repo / "untracked").write_text("current untracked\n")
    return repo


@pytest.mark.parametrize(
    "entry",
    ["periodic", "startup", "linked-startup", "shutdown", "cleanup", "forced-cleanup", "refused-seed", "refused-goal"],
)
def test_preserve_stashes_at_every_hygiene_entry(repository: Path, tmp_path: Path, entry: str) -> None:
    repo = repository
    workdir = repo
    if entry == "linked-startup":
        workdir = tmp_path / "linked"
        _git(repo, "worktree", "add", "-b", "linked", str(workdir))
    stashes_before = _git(repo, "stash", "list", "--format=%H %gs")
    assert len(stashes_before.splitlines()) == 2
    index_before = _git(repo, "ls-files", "--stage")

    if entry == "periodic":
        run_hygiene(workdir)
    elif entry in ("startup", "linked-startup"):
        bootstrap._run_git_hygiene(workdir)
    elif entry == "shutdown":
        orch = SimpleNamespace(
            _workdir=workdir,
            _audit_mode=False,
            _agents={},
            _heartbeat_client=None,
            _pending_ruff_future=None,
            _pending_test_future=None,
            _executor_drained=True,
        )
        with patch.object(orchestrator_cleanup, "save_session_state"):
            orchestrator_cleanup.cleanup(orch)
    elif entry in ("cleanup", "forced-cleanup"):
        args = ["--yes", "--workdir", str(workdir)]
        if entry == "forced-cleanup":
            args.append("--force")
        result = CliRunner().invoke(cleanup_cmd, args)
        assert result.exit_code == 0, result.output
        assert "Git stashes left intact." in result.output
    else:
        (workdir / ".sdd").mkdir()
        (workdir / ".bernstein").mkdir()
        (workdir / ".bernstein" / "rules.yaml").write_text("rules: [{id: broken, type: typo}]\n")
        with (
            patch.object(bootstrap, "_acquire_pid_lock"),
            patch.object(bootstrap, "_resolve_auth_token", return_value="synthetic"),
            patch.object(bootstrap, "preflight_checks") as preflight,
            patch.object(bootstrap, "supervised_server") as server,
            patch.object(bootstrap, "_start_spawner") as spawner,
            patch.object(bootstrap, "_start_watchdog") as watchdog,
            pytest.raises(SystemExit) as refused,
        ):
            if entry == "refused-seed":
                seed = workdir / "bernstein.yaml"
                seed.write_text("goal: synthetic\ncli: codex\n")
                bootstrap.bootstrap_from_seed(seed, workdir)
            else:
                bootstrap.bootstrap_from_goal("synthetic", workdir, cli="codex")
        assert refused.value.code == 3
        preflight.assert_not_called()
        server.assert_not_called()
        spawner.assert_not_called()
        watchdog.assert_not_called()

    # A subsequent restart must not change the stash reflog or current human state.
    assert _git(repo, "stash", "list", "--format=%H %gs") == stashes_before
    bootstrap._run_git_hygiene(workdir)
    assert _git(repo, "stash", "list", "--format=%H %gs") == stashes_before
    assert _git(repo, "ls-files", "--stage") == index_before
    assert (repo / "tracked").read_text() == "current unstaged\n"
    assert (repo / "untracked").read_text() == "current untracked\n"

    # Recover each entry with its original index and untracked payload intact.
    for offset, label in enumerate(("second", "first")):
        recovery = tmp_path / f"recover-{label}"
        _git(repo, "worktree", "add", "--detach", str(recovery))
        _git(recovery, "stash", "apply", "--index", f"stash@{{{offset}}}")
        assert _git(recovery, "show", ":tracked") == f"{label} staged\n"
        assert (recovery / "tracked").read_text() == f"{label} unstaged\n"
        assert (recovery / "untracked").read_text() == f"{label} untracked\n"
    assert _git(repo, "stash", "list", "--format=%H %gs") == stashes_before
