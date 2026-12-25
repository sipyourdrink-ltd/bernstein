"""The last-green pull request must link the run that attested its current rows.

The pull request stays open across nights while its branch is force-pushed, and
its body becomes the squash commit message. These tests run the real workflow
step with stand-ins for ``gh``, ``git`` and ``uv`` that record their arguments.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github/workflows/adapter-conformance-canary.yml"
RUN_URL = "https://github.com/example/project/actions/runs/222"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None or shutil.which("jq") is None,
    reason="the workflow step is a bash script, and gh filters its answer with jq",
)

STAND_IN = """#!{python}
import json, os, subprocess, sys
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
with open(os.environ["CALL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps([name, *args]) + "\\n")
if name == "git" and args[:1] == ["diff"]:
    sys.exit(1)
if name == "gh" and args[:2] == ["pr", "list"]:
    query = args[args.index("--jq") + 1]
    subprocess.run(["jq", "-r", query], input=os.environ["OPEN_PRS"], text=True, check=True)
"""


def _proposal_script() -> str:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["canary"]["steps"]
    (step,) = [step for step in steps if step.get("name") == "Propose last-green regeneration PR"]
    script = step["run"]
    for expression, value in {
        "${{ github.server_url }}": "https://github.com",
        "${{ github.repository }}": "example/project",
        "${{ github.run_id }}": "222",
    }.items():
        script = script.replace(expression, value)
    assert "${{" not in script
    return script


def _pr(number: int, *, fork: bool = False) -> dict[str, object]:
    return {"number": number, "isCrossRepository": fork}


def _run_step(tmp_path: Path, *, open_prs: list[dict[str, object]]) -> list[list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("gh", "git", "uv"):
        tool = bin_dir / name
        tool.write_text(STAND_IN.format(python=sys.executable), encoding="utf-8")
        tool.chmod(0o755)
    log = tmp_path / "calls.jsonl"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "CALL_LOG": str(log),
        "OPEN_PRS": json.dumps(open_prs),
        "GH_TOKEN": "stand-in",
        "REPO": "example/project",
    }
    subprocess.run(["bash", "-c", _proposal_script()], cwd=tmp_path, env=env, check=True, timeout=60)
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _is_write(call: list[str]) -> bool:
    return call[0] == "gh" and call[1:3] != ["pr", "list"]


@pytest.mark.parametrize("open_prs", [[_pr(41)], [_pr(99, fork=True), _pr(41)]], ids=["alone", "next-to-a-fork"])
def test_open_proposal_gets_the_link_of_the_current_run(tmp_path: Path, open_prs: list[dict[str, object]]) -> None:
    calls = _run_step(tmp_path, open_prs=open_prs)

    (update,) = [call for call in calls if _is_write(call)]
    assert update[1:5] == ["api", "-X", "PATCH", "repos/example/project/pulls/41"]
    (body,) = [arg.removeprefix("body=") for arg in update if arg.startswith("body=")]
    assert body.endswith(f"\n\nWorkflow run: {RUN_URL}")
    pushed = next(index for index, call in enumerate(calls) if call[:2] == ["git", "push"])
    assert pushed < calls.index(update)


@pytest.mark.parametrize("open_prs", [[], [_pr(99, fork=True)]], ids=["none", "only-a-fork"])
def test_new_proposal_links_the_current_run(tmp_path: Path, open_prs: list[dict[str, object]]) -> None:
    calls = _run_step(tmp_path, open_prs=open_prs)

    (create,) = [call for call in calls if _is_write(call)]
    assert create[1:3] == ["pr", "create"]
    assert create[create.index("--body") + 1].endswith(f"\n\nWorkflow run: {RUN_URL}")
