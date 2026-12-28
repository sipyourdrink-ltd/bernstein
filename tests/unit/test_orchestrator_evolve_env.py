"""Evolve mode starts the project's tests and linter with a filtered environment.

A script stands in for ``uv``. It writes down the environment it received and
fails like a suite that misses a variable. Every value is a canary made up here.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bernstein.core.orchestration.orchestrator_evolve import (
    _environment,
    evolve_auto_commit,
    run_pytest,
    run_ruff_check,
)
from bernstein.core.quality.quality_gates import QualityGatesConfig

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="stands in for uv with a shebang script")

_CANARY = "canary-value"
_BLOCKED = ("BERNSTEIN_AUTH_TOKEN", "BERNSTEIN_HOOK_SECRET", "CF_ACCESS_CLIENT_SECRET")
_WITHHELD = ("ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "SSH_AUTH_SOCK")

_FAKE_UV = """\
import json, os, pathlib, sys

with pathlib.Path(sys.argv[1]).open("a", encoding="utf-8") as out:
    out.write(json.dumps(dict(os.environ)) + "\\n")
print("KeyError: 'DATABASE_URL'", file=sys.stderr)
sys.exit(1)
"""


class _Project:
    """A git repository with uncommitted work, and a ``uv`` that records its environment."""

    def __init__(self, base: Path) -> None:
        self.root = base / "project"
        self.root.mkdir()
        self.out = base / "child-env.jsonl"
        self.bin = base / "bin"
        self.bin.mkdir()
        script = base / "fake_uv.py"
        script.write_text(_FAKE_UV, encoding="utf-8")
        uv = self.bin / "uv"
        uv.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "{self.out}"\n', encoding="utf-8")
        uv.chmod(0o755)
        for name in ("changed.py", "deleted.py"):
            (self.root / name).write_text("old\n", encoding="utf-8")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "init")
        (self.root / "changed.py").write_text("work\n", encoding="utf-8")
        (self.root / "added.py").write_text("work\n", encoding="utf-8")
        (self.root / "deleted.py").unlink()

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout

    def orchestrator(self, *passthrough: str) -> Any:
        config = QualityGatesConfig(env_passthrough=list(passthrough)) if passthrough else None
        return SimpleNamespace(_workdir=self.root, _quality_gate_config=config)

    def seen(self) -> dict[str, str]:
        """Return what the last child saw. Fails if no child ran."""
        return json.loads(self.out.read_text(encoding="utf-8").splitlines()[-1])


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Project:
    project = _Project(tmp_path)
    monkeypatch.setenv("PATH", f"{project.bin}{os.pathsep}{os.environ['PATH']}")
    for name in (*_BLOCKED, *_WITHHELD):
        monkeypatch.setenv(name, _CANARY)
    return project


_LAUNCHES = pytest.mark.parametrize("launch", [run_pytest, evolve_auto_commit, run_ruff_check])


@_LAUNCHES
def test_project_code_gets_no_secrets(launch: Any, project: _Project) -> None:
    launch(project.orchestrator())

    env = project.seen()
    assert sorted(set(env) & {*_BLOCKED, *_WITHHELD}) == []
    assert _CANARY not in env.values()
    assert env["PATH"]


@_LAUNCHES
def test_only_listed_names_pass_and_never_our_own_credentials(launch: Any, project: _Project) -> None:
    launch(project.orchestrator("DATABASE_URL", *_BLOCKED))

    assert set(project.seen()) & {*_BLOCKED, *_WITHHELD} == {"DATABASE_URL"}


@pytest.mark.parametrize("launch", [run_pytest, evolve_auto_commit])
def test_failed_tests_name_what_was_withheld(launch: Any, project: _Project, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        launch(project.orchestrator())

    (warning,) = [r.getMessage() for r in caplog.records if "tests failed" in r.getMessage()]
    # The variable the output mentions comes first.
    assert "withheld from this gate: DATABASE_URL, " in warning
    assert "quality_gates.env_passthrough" in warning
    assert _CANARY not in caplog.text


def test_repeated_launches_log_the_withheld_names_once(project: _Project, caplog: pytest.LogCaptureFixture) -> None:
    _environment.cache_clear()
    with caplog.at_level(logging.INFO):
        for _ in range(2):
            run_ruff_check(project.orchestrator())

    assert len([r for r in caplog.records if "run without these" in r.getMessage()]) == 1
    assert _CANARY not in caplog.text


def test_failed_tests_leave_the_work_of_the_cycle_staged(project: _Project) -> None:
    head = project.git("rev-parse", "HEAD")

    assert not evolve_auto_commit(project.orchestrator())

    assert project.git("rev-parse", "HEAD") == head
    assert project.git("status", "--porcelain").splitlines() == ["A  added.py", "M  changed.py", "D  deleted.py"]
    assert (project.root / "changed.py").read_text(encoding="utf-8") == "work\n"
