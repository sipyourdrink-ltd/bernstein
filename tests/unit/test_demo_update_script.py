"""``docker/demo-ui/update.sh`` deploys only a commit whose CI gate is green.

The script runs for real against a local bare ``origin`` and a clone with
three commits. ``docker`` and ``curl`` are stubs on ``PATH``: the first
records compose calls and tracks which commit "runs", the second answers the
GitHub check-runs API from per-commit JSON files and ``/health`` from the
running commit. ``sleep`` is a no-op so the health wait does not stall.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None or shutil.which("git") is None,
    reason="update.sh needs bash and git",
)

_DEMO_UI = Path(__file__).resolve().parents[2] / "docker" / "demo-ui"

_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$STUB_DIR/calls"
case "$1" in
  inspect) cat "$STUB_DIR/running" 2>/dev/null; exit 0 ;;
  compose)
    if [[ " $* " == *" up "* ]]; then printf '%s' "$BERNSTEIN_BUILD_SHA" > "$STUB_DIR/running"; fi
    exit 0 ;;
esac
exit 0
"""

_CURL = """#!/usr/bin/env bash
url="${@: -1}"
case "$url" in
  */health)
    running="$(cat "$STUB_DIR/running" 2>/dev/null || true)"
    [[ -n "$running" && "$running" == "$(cat "$STUB_DIR/unhealthy" 2>/dev/null)" ]] && exit 22
    exit 0 ;;
  */commits/*/check-runs*)
    sha="${url#*/commits/}"; sha="${sha%%/*}"
    [[ -f "$STUB_DIR/ci/$sha" ]] && { cat "$STUB_DIR/ci/$sha"; exit 0; }
    exit 22 ;;
esac
exit 22
"""


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@dataclass
class _Rig:
    root: Path
    clone: Path
    shas: list[str]

    @property
    def stub(self) -> Path:
        return self.root / "stub"

    def ci(self, sha: str, *runs: dict[str, Any]) -> None:
        (self.stub / "ci" / sha).write_text(json.dumps({"check_runs": list(runs)}), encoding="utf-8")

    def green(self, sha: str) -> None:
        self.ci(sha, {"id": 1, "status": "completed", "conclusion": "success"})

    def set_running(self, sha: str) -> None:
        (self.stub / "running").write_text(sha, encoding="utf-8")

    def set_unhealthy(self, sha: str) -> None:
        (self.stub / "unhealthy").write_text(sha, encoding="utf-8")

    @property
    def running(self) -> str:
        path = self.stub / "running"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    @property
    def deploys(self) -> int:
        calls = self.stub / "calls"
        lines = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        return sum(1 for line in lines if line.startswith("compose") and " up " in f" {line} ")

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        full_env = {
            **os.environ,
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "STUB_DIR": str(self.stub),
            "BERNSTEIN_DEMO_BRANCH": "main",
            **env,
        }
        full_env.pop("GITHUB_TOKEN", None)
        return subprocess.run(
            ["bash", str(self.clone / "docker" / "demo-ui" / "update.sh"), *args],
            cwd=self.clone,
            env=full_env,
            capture_output=True,
            text=True,
            timeout=60,
        )


@pytest.fixture()
def rig(tmp_path: Path) -> _Rig:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
    _git(clone, "checkout", "-q", "-b", "main")
    (clone / "docker" / "demo-ui").mkdir(parents=True)
    shutil.copy(_DEMO_UI / "update.sh", clone / "docker" / "demo-ui" / "update.sh")
    (clone / "docker" / "demo-ui" / "compose.yaml").write_text("name: demo\n", encoding="utf-8")
    shas: list[str] = []
    for index in range(3):
        (clone / "marker.txt").write_text(f"{index}\n", encoding="utf-8")
        _git(clone, "add", "-A")
        _git(clone, "commit", "-q", "-m", f"commit {index}")
        shas.append(_git(clone, "rev-parse", "HEAD"))
    _git(clone, "push", "-q", "origin", "main")

    (tmp_path / "bin").mkdir()
    _executable(tmp_path / "bin" / "docker", _DOCKER)
    _executable(tmp_path / "bin" / "curl", _CURL)
    _executable(tmp_path / "bin" / "sleep", "#!/bin/sh\nexit 0\n")
    (tmp_path / "stub" / "ci").mkdir(parents=True)
    return _Rig(root=tmp_path, clone=clone, shas=shas)


def test_a_green_tip_is_deployed(rig: _Rig) -> None:
    *_, tip = rig.shas
    rig.green(tip)

    result = rig.run()

    assert result.returncode == 0, result.stderr
    assert rig.running == tip
    assert rig.deploys == 1


def test_a_tip_still_in_ci_falls_back_to_the_newest_green_commit(rig: _Rig) -> None:
    _, middle, tip = rig.shas
    rig.ci(tip, {"id": 5, "status": "in_progress", "conclusion": None})
    rig.green(middle)

    result = rig.run()

    assert result.returncode == 0, result.stderr
    assert rig.running == middle
    assert "is not green yet" in result.stdout


def test_nothing_is_deployed_when_no_commit_is_green(rig: _Rig) -> None:
    result = rig.run()

    assert result.returncode == 0, result.stderr
    assert "no commit with a green" in result.stdout
    assert rig.running == ""
    assert rig.deploys == 0


def test_a_running_commit_stays_when_newer_ones_are_not_green(rig: _Rig) -> None:
    """The search stops at the running commit, so the demo is never downgraded."""
    oldest, *_ = rig.shas
    rig.set_running(oldest)

    result = rig.run()

    assert result.returncode == 0, result.stderr
    assert "up to date" in result.stdout
    assert rig.running == oldest
    assert rig.deploys == 0


def test_a_failed_check_run_is_not_green(rig: _Rig) -> None:
    *_, tip = rig.shas
    rig.ci(tip, {"id": 1, "status": "completed", "conclusion": "failure"})

    result = rig.run()

    assert "no commit with a green" in result.stdout
    assert rig.deploys == 0


def test_the_newest_check_run_decides(rig: _Rig) -> None:
    """A re-run that failed after an earlier success is not green."""
    *_, tip = rig.shas
    rig.ci(
        tip,
        {"id": 1, "status": "completed", "conclusion": "success"},
        {"id": 2, "status": "completed", "conclusion": "failure"},
    )

    rig.run()

    assert rig.deploys == 0


def test_an_unreachable_api_is_not_green_and_stays_quiet(rig: _Rig) -> None:
    """No record for a commit (the stub answers 404) never counts as passing."""
    result = rig.run()

    assert result.returncode == 0, result.stderr
    assert rig.deploys == 0
    assert "Traceback" not in result.stderr


def test_it_never_walks_back_past_the_running_commit(rig: _Rig) -> None:
    oldest, middle, _ = rig.shas
    rig.set_running(middle)
    rig.green(oldest)  # older than what runs; must not be chosen

    result = rig.run()

    assert result.returncode == 0, result.stderr
    assert "up to date" in result.stdout
    assert rig.running == middle
    assert rig.deploys == 0


def test_force_redeploys_the_running_commit(rig: _Rig) -> None:
    *_, tip = rig.shas
    rig.set_running(tip)
    rig.green(tip)

    result = rig.run("--force")

    assert result.returncode == 0, result.stderr
    assert rig.deploys == 1
    assert rig.running == tip


def test_an_unhealthy_build_rolls_back_to_the_previous_image(rig: _Rig) -> None:
    oldest, *_, tip = rig.shas
    rig.set_running(oldest)
    rig.green(tip)
    rig.set_unhealthy(tip)

    result = rig.run()

    assert result.returncode == 1
    assert "rolling back" in result.stdout
    assert rig.running == oldest


def test_the_gate_can_be_skipped_explicitly(rig: _Rig) -> None:
    *_, tip = rig.shas

    result = rig.run(BERNSTEIN_DEMO_SKIP_CI_CHECK="1")

    assert result.returncode == 0, result.stderr
    assert rig.running == tip
