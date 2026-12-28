"""The evolution sandbox runs a proposal's code with a filtered environment.

Each sandbox test uses a real git worktree and a real child process that writes
down the environment it received. Every value is a canary made up here.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from bernstein.cli.commands.evolve_cmd import evolve_run
from bernstein.core.orchestration.orchestrator_evolve import make_evolution_loop
from bernstein.core.quality.quality_gates import QualityGatesConfig
from bernstein.evolution.loop import EvolutionLoop
from bernstein.evolution.sandbox import SandboxValidator
from bernstein.evolution.types import RiskLevel, SandboxResult, UpgradeProposal

_CANARY = "canary-value"
_BLOCKED = ("BERNSTEIN_AUTH_TOKEN", "BERNSTEIN_HOOK_SECRET", "CF_ACCESS_CLIENT_SECRET")
_WITHHELD = ("ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "SSH_AUTH_SOCK")

_ORIGINAL = "print('1 passed')\n"


class _Project:
    """A git repository whose test script a proposal replaces."""

    def __init__(self, base: Path) -> None:
        self.root = base / "project"
        self.root.mkdir()
        self.out = base / "child-env.json"
        self.command = f'"{Path(sys.executable).as_posix()}" check.py'
        (self.root / "check.py").write_text(_ORIGINAL, encoding="utf-8")
        self._git("init", "-q")
        self._git("add", "check.py")
        self._git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "init")

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def diff(self, *lines: str) -> str:
        """Return a proposal that replaces the test script with *lines*."""
        added = "".join(f"+{line}\n" for line in lines)
        return (
            "diff --git a/check.py b/check.py\n--- a/check.py\n+++ b/check.py\n"
            f"@@ -1 +1,{len(lines)} @@\n-{_ORIGINAL}{added}"
        )

    def dump_env(self) -> str:
        """Return a proposal whose test script writes down its environment."""
        return self.diff(
            "import json, os, pathlib",
            f"pathlib.Path({self.out.as_posix()!r}).write_text(json.dumps(dict(os.environ)), encoding='utf-8')",
            "print('1 passed')",
        )

    def seen(self) -> dict[str, str]:
        """Return what the child saw. Fails if no child ran."""
        return json.loads(self.out.read_text(encoding="utf-8"))


@pytest.fixture
def project(tmp_path: Path) -> _Project:
    return _Project(tmp_path)


@pytest.fixture(autouse=True)
def _canaries(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*_BLOCKED, *_WITHHELD):
        monkeypatch.setenv(name, _CANARY)


def _validate(sandbox: SandboxValidator, diff: str) -> SandboxResult:
    return sandbox.validate("p-1", diff)


def _create_sandbox(sandbox: SandboxValidator, diff: str) -> SandboxResult:
    proposal = MagicMock(spec=UpgradeProposal)
    proposal.id = "p-1"
    proposal.risk_level = RiskLevel.L2_LOGIC
    proposal.diff = diff
    return sandbox.create_sandbox(proposal)


_ENTRY_POINTS = pytest.mark.parametrize("run", [_validate, _create_sandbox])


@_ENTRY_POINTS
def test_proposal_code_gets_no_secrets(run: Any, project: _Project) -> None:
    result = run(SandboxValidator(project.root, project.command), project.dump_env())

    assert result.passed, result.error
    env = project.seen()
    assert sorted(set(env) & {*_BLOCKED, *_WITHHELD}) == []
    assert _CANARY not in env.values()
    assert env["PATH"]


@_ENTRY_POINTS
def test_only_listed_names_pass_and_never_our_own_credentials(run: Any, project: _Project) -> None:
    sandbox = SandboxValidator(project.root, project.command, env_passthrough=["DATABASE_URL", *_BLOCKED])

    result = run(sandbox, project.dump_env())

    assert result.passed, result.error
    assert set(project.seen()) & {*_BLOCKED, *_WITHHELD} == {"DATABASE_URL"}


def test_withheld_names_are_logged_without_values(project: _Project, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        _validate(SandboxValidator(project.root, project.command), project.dump_env())

    assert "DATABASE_URL" in caplog.text
    assert _CANARY not in caplog.text


def test_failed_tests_point_to_the_option(project: _Project, caplog: pytest.LogCaptureFixture) -> None:
    result = _validate(SandboxValidator(project.root, project.command), project.diff("print('1 failed')", "exit(1)"))

    assert not result.passed
    assert "quality_gates.env_passthrough" in caplog.text


@_ENTRY_POINTS
@pytest.mark.parametrize("report", ["cannot start", "1 passed, 1 error"])
def test_a_failed_command_without_a_failed_test_does_not_pass(run: Any, report: str, project: _Project) -> None:
    """A suite that misses a withheld variable can stop before it reports a failure."""
    result = run(SandboxValidator(project.root, project.command), project.diff(f"print({report!r})", "exit(3)"))

    assert not result.passed
    assert "exit code 3" in (result.error or "")


# ---------------------------------------------------------------------------
# The operator's list reaches the sandbox
# ---------------------------------------------------------------------------


def test_loop_hands_the_list_to_its_sandbox(project: _Project) -> None:
    loop = EvolutionLoop(project.root / ".sdd", repo_root=project.root, env_passthrough=["DATABASE_URL"])
    loop._sandbox.test_command = project.command

    _validate(loop._sandbox, project.dump_env())

    assert set(project.seen()) & {*_BLOCKED, *_WITHHELD} == {"DATABASE_URL"}


def _loop_arguments(root: Path, seed: str) -> tuple[dict[str, Any], str]:
    """Run ``evolve run`` with *seed*; return what the loop got and the output."""
    (root / ".sdd").mkdir()
    (root / "bernstein.yaml").write_text(seed, encoding="utf-8")
    with patch("bernstein.evolution.loop.EvolutionLoop") as loop:
        loop.return_value.run.return_value = []
        loop.return_value.get_summary.return_value = {
            "experiments_run": 0,
            "proposals_accepted": 0,
            "acceptance_rate": 0.0,
            "total_cost_usd": 0.0,
            "elapsed_seconds": 0.0,
        }
        result = CliRunner().invoke(evolve_run, ["--dir", str(root)])
    assert result.exit_code == 0, result.output
    return loop.call_args.kwargs, " ".join(result.output.split())


def test_command_reads_the_list_from_a_seed_without_a_goal(tmp_path: Path) -> None:
    arguments, _ = _loop_arguments(tmp_path, "quality_gates:\n  env_passthrough: [DATABASE_URL]\n")

    assert arguments["env_passthrough"] == ["DATABASE_URL"]


def test_command_passes_nothing_when_the_list_is_invalid(tmp_path: Path) -> None:
    arguments, output = _loop_arguments(tmp_path, f"quality_gates:\n  env_passthrough: ['TOKEN={_CANARY}']\n")

    assert arguments["env_passthrough"] == []
    assert "quality_gates" in output
    assert _CANARY not in output


@pytest.mark.parametrize(
    ("config", "expected"), [(QualityGatesConfig(env_passthrough=["DATABASE_URL"]), {"DATABASE_URL"}), (None, set())]
)
def test_orchestrator_hands_over_its_list(
    config: QualityGatesConfig | None, expected: set[str], project: _Project
) -> None:
    orch = SimpleNamespace(_workdir=project.root, _governor=None, _quality_gate_config=config)
    loop = make_evolution_loop(orch)
    loop._sandbox.test_command = project.command

    _validate(loop._sandbox, project.dump_env())

    assert set(project.seen()) & {*_BLOCKED, *_WITHHELD} == expected
