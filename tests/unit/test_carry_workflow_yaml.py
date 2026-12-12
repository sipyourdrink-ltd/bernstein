"""Check carry and landed merge-group admission to privileged operations."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"


def load(path):
    return yaml.load(path.read_text(), Loader=yaml.BaseLoader)


def test_queue_release_dispatch_fails_closed_on_carry_or_missing_source():
    jobs = load(WORKFLOWS / "post-ci-dispatcher.yml")["jobs"]
    step = next(step for step in jobs["meta"]["steps"] if step.get("id") == "queue-source")
    assert jobs["meta"]["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert ".head.ref // empty" in step["run"]
    assert '[[ -n "$source_branch" && "$source_branch" != fleet/carry-* ]]' in step["run"]
    assert 'gh api "repos/$REPO/compare/main...$HEAD_SHA"' in step["run"]
    assert '[[ "$status" == behind || "$status" == identical ]]' in step["run"]
    assert "needs.meta.outputs.trusted_queue_source == 'true'" in jobs["auto-release"]["if"]


@pytest.mark.parametrize(
    ("source", "compare", "succeeds"),
    [
        ("fleet/carry-17", "behind", False),
        ("FLEET/CARRY-17", "behind", False),
        ("", "behind", False),
        ("fix/tail", "ahead", False),  # The group can include unmerged carry entries.
        ("fix/tail", "error", False),
        ("fix/tail", "behind", True),
        ("fix/tail", "identical", True),
    ],
)
def test_release_admission_only_after_the_exact_group_lands(tmp_path, source, compare, succeeds):
    jobs = load(WORKFLOWS / "post-ci-dispatcher.yml")["jobs"]
    step = next(step for step in jobs["meta"]["steps"] if step.get("id") == "queue-source")
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        '  */pulls/17) printf "%s\\n" "$SOURCE" ;;\n'
        '  */compare/main...*) [ "$COMPARE" != error ] && printf "%s\\n" "$COMPARE" ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n"
    )
    gh.chmod(0o755)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
        "HEAD_BRANCH": "gh-readonly-queue/main/pr-17-" + "a" * 40,
        "HEAD_SHA": "b" * 40,
        "REPO": "example/repo",
        "SOURCE": source,
        "COMPARE": compare,
        "GITHUB_OUTPUT": str(output),
    }
    subprocess.run(["bash", "-c", step["run"]], env=env, check=compare != "error")
    assert output.read_text() == ("trusted=true\n" if succeeds else "")


def _ref_guard_allows(condition, context):
    """Evaluate the single startsWith predicate extracted from the job's admission."""
    expression = condition.strip().removeprefix("${{").removesuffix("}}").strip()
    parts = re.fullmatch(r"(!?)startsWith\((github\.[\w.]+), '([^']+)'\)", expression)
    assert parts, expression
    negation, field, prefix = parts.groups()
    matches = context[field].casefold().startswith(prefix.casefold())
    return not matches if negation else matches


@pytest.mark.parametrize(
    ("ref", "carry"),
    [
        ("refs/heads/main", False),
        ("refs/heads/release-candidate", False),
        ("refs/heads/fleet/carrying", False),
        ("refs/heads/fleet/carry-17", True),
        ("refs/heads/FLEET/CARRY-17", True),
    ],
)
def test_manual_operator_jobs_admit_the_selected_ref(ref, carry):
    cleanup = load(WORKFLOWS / "cleanup-runs.yml")
    releases = load(WORKFLOWS / "release-major-minor.yml")
    assert set(cleanup["on"]) == set(releases["on"]) == {"workflow_dispatch"}
    context = {"github.ref": ref}
    assert _ref_guard_allows(cleanup["jobs"]["cleanup"]["if"], context) is not carry
    assert _ref_guard_allows(releases["jobs"]["release"]["if"], context) is not carry
    assert _ref_guard_allows(releases["jobs"]["carry-preview"]["if"], context) is carry


@pytest.mark.parametrize(
    ("head_ref", "accepted"),
    [("dependabot/python/library-2", True), ("fleet/carry-42", False), ("FLEET/CARRY-42", False)],
)
def test_carry_auto_merge_cannot_arm_and_preserves_the_dependabot_identity_check(head_ref, accepted):
    workflow = load(WORKFLOWS / "dependabot-auto-merge.yml")
    assert set(workflow["on"]) == {"pull_request"}
    assert workflow["on"]["pull_request"]["types"] == ["opened", "reopened", "synchronize", "ready_for_review"]
    guard, *identity_checks = workflow["jobs"]["auto-merge"]["if"].split(" && ")
    assert _ref_guard_allows(guard, {"github.event.pull_request.head.ref": head_ref}) is accepted
    assert identity_checks == [
        "github.event.pull_request.user.login == 'dependabot[bot]'",
        "github.event.pull_request.user.id == 49699333",
        "github.event.pull_request.user.type == 'Bot'",
    ]


def test_carry_release_preview_runs_the_same_checks_without_release_authority():
    jobs = load(WORKFLOWS / "release-major-minor.yml")["jobs"]
    release, preview = jobs["release"], jobs["carry-preview"]
    assert preview["runs-on"] == "ubuntu-latest"
    assert preview["permissions"] == {"contents": "read", "actions": "read", "checks": "read"}
    assert "environment" not in preview and "secrets." not in repr(preview)
    assert "needs" not in release and "outputs" not in preview
    assert release["environment"] == "automation"
    assert release["permissions"]["contents"] == release["permissions"]["pull-requests"] == "write"
    checkout = next(step for step in preview["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "${{ github.sha }}", "fetch-depth": "0", "persist-credentials": "false"}
    release_steps = {step.get("name"): step for step in release["steps"]}
    preview_steps = {step.get("name"): step for step in preview["steps"]}
    for name in ("Bump version", "Verify CI green", "Generate changelog", "Dry run summary"):
        assert preview_steps[name] == release_steps[name]
    assert preview_steps["Verify CI green"]["env"]["SHA"] == "${{ github.sha }}"
    assert preview_steps["Dry run summary"]["if"] == "inputs.dry_run == true"
    assert (
        preview_steps["Dry run summary"]["env"]["CARRY_PREVIEW"]
        == "${{ startsWith(github.ref, 'refs/heads/fleet/carry-') }}"
    )
    assert "Read-only carry preview" in preview_steps["Dry run summary"]["run"]
    refusal = preview_steps["Refuse carry publication"]
    assert refusal["if"] == "inputs.dry_run == false"
    assert "exit 1" in refusal["run"]
    assert set(preview_steps) == {
        None,
        "Harden runner (audit mode)",
        "Bump version",
        "Verify CI green",
        "Generate changelog",
        "Dry run summary",
        "Refuse carry publication",
    }


@pytest.mark.parametrize(
    ("carry", "explanation"),
    [("true", "Read-only carry preview"), ("false", "A real run opens `auto/bump-v2.0.0`")],
)
def test_release_preview_summary_and_refusal_run_with_only_shell_builtins(tmp_path, carry, explanation):
    job = load(WORKFLOWS / "release-major-minor.yml")["jobs"]["carry-preview"]
    steps = {step.get("name"): step for step in job["steps"]}
    summary = tmp_path / "summary"
    env = {
        "PATH": "",
        "GITHUB_STEP_SUMMARY": str(summary),
        "CARRY_PREVIEW": carry,
        "BUMP_TYPE": "major",
        "OLD_VERSION": "1.0.0",
        "NEW_VERSION": "2.0.0",
        "CHANGELOG": "synthetic changelog",
        "COMMITS": "synthetic revision",
    }
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run([bash, "-c", steps["Dry run summary"]["run"]], cwd=tmp_path, env=env, check=True)
    body = summary.read_text()
    assert "1.0.0 → 2.0.0" in body
    assert "synthetic revision" in body
    assert explanation in body
    if carry == "true":
        assert "A real run opens" not in body
        refused = subprocess.run(
            [bash, "-c", steps["Refuse carry publication"]["run"]],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert refused.returncode == 1
        assert "::error::" in refused.stdout


def test_push_workflows_do_not_target_carry_branches():
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        events = load(path)["on"]
        if isinstance(events, str):
            events = [events]
        if "push" not in events:
            continue
        assert isinstance(events, dict) and isinstance(events["push"], dict), path.name
        push = events["push"]
        trusted_branches = ["main", "release/**"] if path.name == "ci.yml" else ["main"]
        assert push.get("branches") == trusted_branches or (
            "tags" in push and "branches" not in push and "branches-ignore" not in push
        ), path.name
