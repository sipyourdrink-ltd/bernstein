"""Keep the existing analyses reachable while the carry result publisher is designed (#8325).

A job-level carry guard around both the scanner and its upload silently skips
the check. The producers below currently have branch-independent admission.
These tests cover analysis scheduling and reporting policy, not publisher trust.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
SCHEDULE_OR_DISPATCH = "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"


def workflow(filename: str) -> dict:
    return yaml.load((WORKFLOWS / filename).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


@pytest.mark.parametrize(
    ("filename", "job_id", "operation", "count", "event_condition"),
    [
        ("codeql.yml", "analyze", "github/codeql-action/init", 1, None),
        ("codeql.yml", "analyze", "github/codeql-action/autobuild", 1, None),
        ("codeql.yml", "analyze", "github/codeql-action/analyze", 1, None),
        ("dependency-review.yml", "review", "actions/dependency-review-action", 1, None),
        ("zizmor.yml", "zizmor", "zizmorcore/zizmor-action", 1, None),
        ("static-analysis-extended.yml", "semgrep", "uv tool run semgrep scan", 1, None),
        ("static-analysis-extended.yml", "trivy-iac", "aquasecurity/trivy-action", 2, None),
        ("static-analysis-extended.yml", "vulture", "uv tool run vulture", 1, SCHEDULE_OR_DISPATCH),
        ("static-analysis-extended.yml", "refurb", "uv tool run refurb", 1, SCHEDULE_OR_DISPATCH),
        ("static-analysis-extended.yml", "perflint", "uv tool run --from perflint pylint", 1, SCHEDULE_OR_DISPATCH),
        ("scorecard.yml", "analysis", "ossf/scorecard-action", 1, None),
    ],
)
def test_analysis_is_admitted_on_carry_and_ordinary_branches(
    filename: str, job_id: str, operation: str, count: int, event_condition: str | None
) -> None:
    job = workflow(filename)["jobs"][job_id]
    assert job.get("if") == event_condition, f"{filename}/{job_id} changed which branches or events run analysis"
    steps = [
        step
        for step in job["steps"]
        if step.get("uses", "").partition("@")[0] == operation or operation in step.get("run", "")
    ]
    assert len(steps) == count, f"{filename}/{job_id} must still run {operation}"
    assert all("if" not in step for step in steps), f"{filename}/{job_id} gates {operation} after job admission"


def test_dependency_review_keeps_the_manifest_paths_and_failure_report() -> None:
    doc = workflow("dependency-review.yml")
    assert doc["on"] == {
        "pull_request": {
            "branches": ["main"],
            "paths": ["pyproject.toml", "uv.lock", "requirements*.txt", ".github/workflows/**", "Dockerfile"],
        }
    }
    job = doc["jobs"]["review"]
    assert job["name"] == "Dependency review"
    review = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/dependency-review-action@"))
    assert review["with"]["fail-on-severity"] == "high"
    assert review["with"]["comment-summary-in-pr"] == "on-failure"
    assert job.get("continue-on-error", "false") == review.get("continue-on-error", "false") == "false"


def test_zizmor_retains_workflow_and_action_path_filters() -> None:
    events = workflow("zizmor.yml")["on"]
    paths = [".github/workflows/**", ".github/actions/**"]
    assert events["push"] == {"branches": ["main"], "paths": paths}
    assert events["pull_request"] == {"paths": paths}
    assert set(events) == {"push", "pull_request", "schedule", "workflow_dispatch"}


def test_trivy_iac_keeps_the_sarif_report_and_separate_failing_gate() -> None:
    job = workflow("static-analysis-extended.yml")["jobs"]["trivy-iac"]
    scans = [step["with"] for step in job["steps"] if step.get("uses", "").startswith("aquasecurity/trivy-action@")]
    assert [(scan["format"], scan["exit-code"]) for scan in scans] == [("sarif", "0"), ("table", "1")]
    assert all((scan["scan-type"], scan["severity"]) == ("config", "HIGH,CRITICAL") for scan in scans)


def test_scorecard_retains_repository_events_and_both_reporting_destinations() -> None:
    doc = workflow("scorecard.yml")
    assert set(doc["on"]) == {"branch_protection_rule", "schedule", "workflow_dispatch"}
    producer = doc["jobs"]["analysis"]
    scorecard = next(step for step in producer["steps"] if step.get("uses", "").startswith("ossf/scorecard-action@"))
    assert scorecard["with"]["publish_results"] == "true"
    assert scorecard["with"]["results_format"] == "sarif"
    uploader = doc["jobs"]["upload"]
    assert uploader["needs"] == "analysis"
    assert any(step.get("uses", "").startswith("github/codeql-action/upload-sarif@") for step in uploader["steps"])
