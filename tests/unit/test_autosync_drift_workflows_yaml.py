"""Structural assertions for autosync drift workflows."""

from __future__ import annotations

from pathlib import Path
from typing import TypedDict, cast

import yaml

WorkflowStep = TypedDict(
    "WorkflowStep",
    {
        "name": object,
        "run": object,
        "env": dict[str, str],
        "continue-on-error": object,
        "with": object,
    },
    total=False,
)


class WorkflowJob(TypedDict, total=False):
    steps: list[object]


class WorkflowFile(TypedDict, total=False):
    jobs: dict[str, WorkflowJob]


REPO_ROOT = Path(__file__).resolve().parents[2]
# The pre-merge autosync steps live in the consolidated per-PR policy
# workflow (pr-policy.yml); the structural guarantees below are unchanged.
PRE_MERGE = REPO_ROOT / ".github" / "workflows" / "pr-policy.yml"
NIGHTLY = REPO_ROOT / ".github" / "workflows" / "nightly-drift-sweep.yml"


def _load(path: Path) -> WorkflowFile:
    return cast("WorkflowFile", yaml.safe_load(path.read_text(encoding="utf-8")))


def _steps(path: Path, job_name: str) -> list[WorkflowStep]:
    workflow = _load(path)
    jobs = workflow.get("jobs", {})
    assert isinstance(jobs, dict)
    job = jobs.get(job_name)
    assert isinstance(job, dict), f"expected job {job_name!r}"
    steps = job.get("steps", [])
    assert isinstance(steps, list)
    return [cast("WorkflowStep", step) for step in steps if isinstance(step, dict)]


def _step(steps: list[WorkflowStep], name: str) -> WorkflowStep:
    match = next((step for step in steps if step.get("name") == name), None)
    assert match is not None, f"expected step {name!r}"
    return match


def _run(step: WorkflowStep) -> str:
    run = step.get("run", "")
    assert isinstance(run, str)
    return run


def test_pre_merge_setup_and_format_fail_before_commit() -> None:
    steps = _steps(PRE_MERGE, "autosync")
    install = _step(steps, "Install project (for the bernstein CLI)")
    formatter = _step(steps, "Run ruff fix and format")

    assert install.get("continue-on-error") is not True
    run = _run(formatter)
    assert "|| true" not in run
    assert "uv run ruff check . --fix --unsafe-fixes" in run
    assert "uv run ruff format ." in run


def test_pre_merge_has_no_write_access_and_hands_drift_to_the_default_branch() -> None:
    # The named-token push and its checks live in the default branch's
    # pr-publish.yml. A maintenance PR must never have that credential.
    workflow = yaml.safe_load(PRE_MERGE.read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        assert set(job.get("permissions", workflow["permissions"]).values()) <= {"read"}
        assert "secrets." not in str(job)
        assert "git push" not in str(job)
        for step in job["steps"]:
            assert not step.get("uses", "").startswith(("./", "$/"))
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"].get("persist-credentials") is False
                assert "token" not in step["with"]

    steps = _steps(PRE_MERGE, "autosync")
    checkout = _step(steps, "Checkout PR head")
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
    collect = _step(steps, "Collect autosync changes")
    assert collect["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert "git diff --cached" in _run(collect)
    assert "-le 65536" in _run(collect)
    handoff = _step(steps, "Hand drift to the branch publisher")
    assert str(handoff.get("uses", "")).startswith("actions/upload-artifact@")
    assert handoff["with"]["name"] == "pr-autosync-${{ github.run_attempt }}"
    assert handoff["with"]["path"] == "${{ runner.temp }}/autosync.patch"
    assert handoff["with"]["if-no-files-found"] == "error"


def test_nightly_setup_and_format_fail_before_opening_pr() -> None:
    steps = _steps(NIGHTLY, "sweep")
    install = _step(steps, "Install project (for the bernstein CLI)")
    formatter = _step(steps, "Run ruff fix and format")

    assert install.get("continue-on-error") is not True
    run = _run(formatter)
    assert "|| true" not in run
    assert "uv run ruff check . --fix --unsafe-fixes" in run
    assert "uv run ruff format ." in run
