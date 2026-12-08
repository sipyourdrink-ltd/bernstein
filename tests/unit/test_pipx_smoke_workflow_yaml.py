"""The pipx smoke must override shared runner paths and expose its own scripts."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="pipx smoke runs on Unix runners with bash",
)
def test_pipx_smoke_isolates_runner_paths_and_exposes_scripts(tmp_path: Path) -> None:
    workflow = Path(".github/workflows/ci.yml")
    job = yaml.safe_load(workflow.read_text())["jobs"]["install-smoke-pipx"]
    runner_temp = tmp_path / "runner temp"
    env = os.environ | {
        "PIPX_HOME": str(tmp_path / "shared-pipx"),
        "PIPX_BIN_DIR": str(tmp_path / "shared-bin"),
        "GITHUB_PATH": str(tmp_path / "github-path"),
        "GITHUB_ENV": str(tmp_path / "github-env"),
        "RUNNER_TEMP": str(runner_temp),
    }
    Path(env["GITHUB_ENV"]).touch()

    # Stub dependency setup; execute the workflow's actual PATH-publication step.
    tool_bin = tmp_path / "uv tools"
    tool_bin.mkdir()
    uv = tool_bin / "uv"
    uv.write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  "tool install pipx") exit 0 ;;\n'
        '  "tool dir --bin") printf "%s\\n" "$TEST_TOOL_BIN" ;;\n'
        "  *) exit 2 ;;\nesac\n"
    )
    pipx = tool_bin / "pipx"
    pipx.write_text("#!/bin/sh\nexit 0\n")
    for script in (uv, pipx):
        script.chmod(0o755)
    env["TEST_TOOL_BIN"] = str(tool_bin)
    env["PATH"] = f"{tool_bin}{os.pathsep}{os.defpath}"
    step = next(step for step in job["steps"] if step.get("name") == "Install pipx via uv")
    subprocess.run(["bash", "-c", step["run"]], env=env, check=True)

    env.update(line.split("=", 1) for line in Path(env["GITHUB_ENV"]).read_text().splitlines())
    for key in ("PIPX_HOME", "PIPX_BIN_DIR"):
        assert Path(env[key]).is_relative_to(runner_temp), f"{key} inherits a shared runner path"
    app = Path(env["PIPX_BIN_DIR"]) / "bernstein"
    app.parent.mkdir(parents=True)
    app.write_text("#!/bin/sh\nprintf 'job-local-script\\n'\n")
    app.chmod(0o755)
    published_paths = Path(env["GITHUB_PATH"]).read_text().splitlines()
    env["PATH"] = os.pathsep.join([*published_paths, os.defpath])
    assert shutil.which("pipx", path=env["PATH"]) == str(pipx)
    result = subprocess.run(["bernstein"], env=env, text=True, capture_output=True, check=True)
    assert result.stdout == "job-local-script\n"
