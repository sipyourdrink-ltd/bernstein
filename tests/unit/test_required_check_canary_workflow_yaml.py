"""Structural assertions on the required-check name canary.

The canary in ``.github/workflows/required-check-canary.yml`` defends the
single `CI gate` required context configured in branch protection on
`main`. These tests guard the canary itself plus the in-tree invariants
the canary asserts at workflow-run time, so that a refactor cannot
weaken the canary AND drift the required context in the same PR.

Invariants exercised here:

1. ``ci.yml`` exposes a ``ci-gate`` job whose ``name:`` resolves to
   ``CI gate`` on ready pull requests and merge groups, with a separate
   name for skipped draft pull requests.
2. Exactly two files under ``.github/workflows/*.yml`` emit a check-run
   named ``CI gate``: ``ci.yml`` (real aggregator) and
   ``ci-gate-stub.yml`` (synthetic emitter for PRs whose diff is fully
   paths-ignored by ci.yml - see PR opening this allow-list). No other
   workflow may emit this check name.
3. The canary workflow file itself exists and is wired to the
   ``pull_request``/``schedule``/``workflow_dispatch`` triggers, with
   every action SHA-pinned and the verify step asserting the same set
   of invariants.
4. Every context branch protection requires on a PR is also reportable on
   a ``merge_group`` ref, and the diff planner that decides which jobs may
   skip classifies a queued group from the group's own base SHA - so a
   green ``CI gate`` on the queue means the whole combination was built.

``ci.yml``'s ``test-macos`` job used to be pinned to a literal
(non-templated) ``name:`` here too, on the assumption that branch
protection's required context depended on it. It does not - the
repository ruleset requires only the single ``CI gate`` context checked
by invariant 1 above (verified against
``repos/<org>/<repo>/rules/branches/main`` when that constraint was
removed) - so ``test-macos`` may template its name the same way the
``test`` matrix job already does.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - dev env should have pyyaml
    pytest.skip("pyyaml not installed", allow_module_level=True)


CI = Path(".github/workflows/ci.yml")
CANARY = Path(".github/workflows/required-check-canary.yml")
STUB = Path(".github/workflows/ci-gate-stub.yml")
WORKFLOWS_DIR = Path(".github/workflows")

REQUIRED_CONTEXT = "CI gate"
REQUIRED_JOB_KEY = "ci-gate"
DRAFT_AWARE_GATE_NAME = (
    "${{ github.event_name == 'pull_request' && github.event.pull_request.draft"
    f" && 'CI deferred (draft)' || '{REQUIRED_CONTEXT}' }}}}"
)
RPM_SMOKE_JOB_KEY = "install-smoke-rpm"
TOPOLOGY_REPORT_PATH = "docs/operations/ci-topology.md"
TOPOLOGY_REPORT_UNIGNORE = f"!{TOPOLOGY_REPORT_PATH}"

# Allow-listed `CI gate` emitters. Branch protection still depends on
# a single required-context *name*, but two workflow files now legitimately
# produce it:
#   - ci.yml::ci-gate       - real rolled-up aggregator
#   - ci-gate-stub.yml::ci-gate - synthetic success for PRs whose diff is
#     entirely contained in ci.yml's paths-ignore list, otherwise such PRs
#     are permanently BLOCKED (e.g. Renovate lockfile bumps under
#     sdk/typescript/** or packages/vscode/**).
ALLOWED_CI_GATE_EMITTERS = {
    (CI, REQUIRED_JOB_KEY),
    (STUB, REQUIRED_JOB_KEY),
}


@pytest.fixture(scope="module")
def ci_doc() -> dict[str, object]:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def canary_text() -> str:
    return CANARY.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def canary_doc(canary_text: str) -> dict[str, object]:
    return yaml.safe_load(canary_text)


# ---------------------------------------------------------------------------
# Invariants on ci.yml that branch protection depends on
# ---------------------------------------------------------------------------


def test_ci_gate_job_exists(ci_doc: dict[str, object]) -> None:
    jobs = ci_doc.get("jobs")
    assert isinstance(jobs, dict)
    job = jobs.get(REQUIRED_JOB_KEY)
    assert isinstance(job, dict), (
        f"ci.yml must keep a `{REQUIRED_JOB_KEY}` job -- it produces the `{REQUIRED_CONTEXT}` required check on `main`."
    )


def test_ci_gate_name_preserves_the_required_context_outside_drafts(ci_doc: dict[str, object]) -> None:
    jobs = ci_doc.get("jobs")
    assert isinstance(jobs, dict)
    job = jobs[REQUIRED_JOB_KEY]
    assert isinstance(job, dict)
    assert job.get("name") == DRAFT_AWARE_GATE_NAME, (
        f"ci-gate must publish {REQUIRED_CONTEXT!r} on ready PRs and every merge group. "
        "A skipped draft must use a different name because GitHub treats skipped jobs as successful."
    )


def test_test_macos_name_may_be_templated(ci_doc: dict[str, object]) -> None:
    """`test-macos` is no longer pinned to a literal `name:`.

    Branch protection's required context is `CI gate` alone (see
    `test_ci_gate_name_preserves_the_required_context_outside_drafts` above), not this job's
    display name, so it may template like the `test` matrix job does (e.g.
    to carry a shard index). This test exists so a future change cannot
    silently reintroduce the stale literal-name lock without the removal
    being visible here too.
    """
    jobs = ci_doc.get("jobs")
    assert isinstance(jobs, dict)
    job = jobs.get("test-macos")
    assert isinstance(job, dict), "ci.yml must keep a `test-macos` job."
    name = job.get("name")
    assert isinstance(name, str) and name.startswith("Test (macos") and "Python 3.13" in name, (
        f"`test-macos.name` is {name!r}; expected it to still identify the macOS Python-3.13 test leg."
    )


def test_install_smoke_rpm_is_gated_on_rpm_relevance(ci_doc: dict[str, object]) -> None:
    """`install-smoke-rpm` must skip diffs it cannot regress (#3947).

    The job installs the newest *released* PyPI version, not this tree's
    source, so an ordinary src/ or tests/ change cannot exercise anything
    it checks. Without this gate a defect in a past release red-gates
    every subsequent PR and merge-queue batch until a new release ships.
    """
    jobs = ci_doc.get("jobs")
    assert isinstance(jobs, dict)
    job = jobs.get(RPM_SMOKE_JOB_KEY)
    assert isinstance(job, dict), f"ci.yml must keep an `{RPM_SMOKE_JOB_KEY}` job"
    needs = job.get("needs") or []
    assert "determine-changes" in needs, (
        f"`{RPM_SMOKE_JOB_KEY}` must depend on `determine-changes` to read its `rpm_relevant_changed` output."
    )
    condition = " ".join(str(job.get("if", "")).split())
    assert condition == "needs.determine-changes.outputs.rpm_relevant_changed == 'true'", (
        f"`{RPM_SMOKE_JOB_KEY}.if` is {condition!r}; expected it to gate on the planner's "
        "rpm_relevant_changed output, otherwise the job silently rejoins the every-merge "
        "path. If this changed intentionally, update the CI gate roll-up's "
        "RPM_SMOKE_SKIPPABLE tolerance in the same PR."
    )


def _emits_required_context(name: object) -> bool:
    """True when a job's ``name:`` can post a ``CI gate`` check run.

    The stub resolves its name from a guard verdict, so ``CI gate``
    appearing as a quoted branch of a ``${{ ... }}`` expression counts as
    an emitter. Matching only the bare literal would let a third emitter
    hide behind a template.
    """
    if not isinstance(name, str):
        return False
    if name == REQUIRED_CONTEXT:
        return True
    if "${{" not in name:
        return False
    return REQUIRED_CONTEXT in re.findall(r"'([^']*)'", name)


def test_ci_gate_check_run_name_emitters_are_allow_listed() -> None:
    """Only the allow-listed workflow files may emit a `CI gate` check.

    Two emitters are intentional:
      * ``ci.yml::ci-gate`` -- the real aggregator that rolls up every
        required upstream job.
      * ``ci-gate-stub.yml::ci-gate`` -- a synthetic success for PRs whose
        diff is entirely contained in ci.yml's ``paths-ignore`` list (so
        ci.yml never fires). Without this stub such PRs sit ``BLOCKED``
        on ``main`` indefinitely (Renovate lockfile bumps for
        ``sdk/typescript/**`` were the originally reported regression).
        It publishes the context only when its guard proves every changed
        path is ignored -- see
        ``tests/unit/test_ci_gate_stub_workflow_yaml.py``.

    Any additional emitter is rejected so a future refactor cannot
    weaken branch protection by silently introducing a third source
    of the required context.
    """
    seen: list[str] = []
    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        if not isinstance(wf, dict):
            continue
        jobs = wf.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for key, body in jobs.items():
            if not isinstance(body, dict):
                continue
            if not _emits_required_context(body.get("name")):
                continue
            seen.append(f"{wf_path}:{key}")

    seen_pairs = set()
    for entry in seen:
        wf_str, key = entry.rsplit(":", 1)
        seen_pairs.add((Path(wf_str), key))

    unexpected = seen_pairs - ALLOWED_CI_GATE_EMITTERS
    missing = ALLOWED_CI_GATE_EMITTERS - seen_pairs
    assert not unexpected, (
        f"Unexpected emitters of {REQUIRED_CONTEXT!r}: {sorted(unexpected)}. "
        "Branch protection's required context is allow-listed to "
        f"{sorted(ALLOWED_CI_GATE_EMITTERS)} only."
    )
    assert not missing, (
        f"Missing expected emitters of {REQUIRED_CONTEXT!r}: {sorted(missing)}. "
        "Both ci.yml::ci-gate and ci-gate-stub.yml::ci-gate must remain."
    )


# ---------------------------------------------------------------------------
# Invariants on the canary workflow itself
# ---------------------------------------------------------------------------


def test_canary_workflow_exists() -> None:
    assert CANARY.exists(), "required-check name canary workflow is missing"


def test_canary_has_pull_request_schedule_and_dispatch_triggers(
    canary_doc: dict[str, object],
) -> None:
    # PyYAML 1.1 parses bare ``on:`` as the boolean True; tolerate both.
    on = canary_doc.get(True, canary_doc.get("on"))
    assert isinstance(on, dict)
    assert "pull_request" in on, "canary must run on PRs that touch workflow files"
    assert "schedule" in on, "canary must run on a weekly cron"
    assert "workflow_dispatch" in on, "canary must be manually runnable"


def test_canary_pull_request_paths_filtered_to_workflows(
    canary_doc: dict[str, object],
) -> None:
    on = canary_doc.get(True, canary_doc.get("on"))
    assert isinstance(on, dict)
    pr = on.get("pull_request")
    assert isinstance(pr, dict)
    paths = pr.get("paths") or []
    assert any(".github/workflows/" in p for p in paths), "canary should only fire on PRs that modify workflow files"


def test_canary_actions_pinned_to_sha(canary_text: str) -> None:
    """Every ``uses:`` must reference a 40-char SHA, not a tag."""
    uses_lines = [m.group(0) for m in re.finditer(r"uses:\s*[^\s#]+", canary_text)]
    pattern = re.compile(r"uses:\s*[\w./-]+@[0-9a-f]{40}\b")
    for line in uses_lines:
        assert pattern.match(line), f"action not pinned to 40-char SHA: {line}"


def test_canary_permissions_locked_down(canary_doc: dict[str, object]) -> None:
    # Workflow-level permissions are empty; job-level grants only `contents: read`.
    perms = canary_doc.get("permissions")
    assert perms == {} or perms == "{}"
    jobs = canary_doc.get("jobs")
    assert isinstance(jobs, dict)
    verify = jobs.get("verify")
    assert isinstance(verify, dict)
    job_perms = verify.get("permissions")
    assert isinstance(job_perms, dict)
    assert job_perms == {"contents": "read"}


def test_canary_asserts_required_context_name(canary_text: str) -> None:
    """The literal expected context names must appear in the canary env block."""
    assert f'REQUIRED_CONTEXT: "{REQUIRED_CONTEXT}"' in canary_text
    assert f'REQUIRED_JOB_KEY: "{REQUIRED_JOB_KEY}"' in canary_text


def test_canary_verifier_accepts_the_workflow_contract(canary_doc: dict[str, object]) -> None:
    jobs = canary_doc["jobs"]
    assert isinstance(jobs, dict)
    step = next(s for s in jobs["verify"]["steps"] if s.get("name") == "Verify required-check invariants")
    match = re.search(r"<<'PY'\n(.*?)\n\s*PY\b", step["run"], re.DOTALL)
    assert match is not None, "the canary verifier must keep its Python heredoc"
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(match.group(1))],
        env=step["env"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# Invariants on the synthetic CI gate stub
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stub_doc() -> dict[str, object]:
    return yaml.safe_load(STUB.read_text(encoding="utf-8"))


def test_stub_workflow_exists() -> None:
    assert STUB.exists(), (
        "ci-gate-stub.yml is missing. Without it, PRs whose diff is entirely "
        "paths-ignored by ci.yml sit BLOCKED on `main` because the required "
        "`CI gate` context is never published."
    )


def test_stub_can_emit_ci_gate_check(stub_doc: dict[str, object]) -> None:
    """The stub must keep a job able to publish the required context.

    It resolves the name from its guard verdict rather than hard-coding
    it, so the assertion is "``CI gate`` is a reachable branch of the
    name expression". That the *other* branch is not ``CI gate``, and
    that the verdict is derived honestly, is asserted in
    ``tests/unit/test_ci_gate_stub_workflow_yaml.py``.
    """
    jobs = stub_doc.get("jobs")
    assert isinstance(jobs, dict)
    job = jobs.get(REQUIRED_JOB_KEY)
    assert isinstance(job, dict), f"ci-gate-stub.yml must define a `{REQUIRED_JOB_KEY}` job."
    name = job.get("name")
    assert _emits_required_context(name), (
        f"ci-gate-stub.yml::{REQUIRED_JOB_KEY}.name must be able to resolve to "
        f"{REQUIRED_CONTEXT!r} so branch protection's required context "
        f"is satisfied on paths-ignored-only PRs; found {name!r}."
    )


def test_stub_paths_mirror_ci_paths_ignore(ci_doc: dict[str, object], stub_doc: dict[str, object]) -> None:
    """The stub's ``paths:`` list MUST be identical to ci.yml's
    ``pull_request.paths-ignore:`` list. Otherwise a PR could fail both
    filters and emit no `CI gate` check at all (BLOCKED forever), or
    succeed both and waste a runner.
    """
    ci_on = ci_doc.get(True, ci_doc.get("on"))
    assert isinstance(ci_on, dict)
    pr = ci_on.get("pull_request")
    assert isinstance(pr, dict)
    ci_paths_ignore = pr.get("paths-ignore")
    assert isinstance(ci_paths_ignore, list)

    stub_on = stub_doc.get(True, stub_doc.get("on"))
    assert isinstance(stub_on, dict)
    stub_pr = stub_on.get("pull_request")
    assert isinstance(stub_pr, dict)
    stub_paths = stub_pr.get("paths")
    assert isinstance(stub_paths, list)

    assert stub_paths == ci_paths_ignore, (
        "ci-gate-stub.yml `paths:` must mirror ci.yml `pull_request.paths-ignore:` exactly.\n"
        f"  ci.yml paths-ignore : {ci_paths_ignore}\n"
        f"  stub paths          : {stub_paths}\n"
        "When you add or remove an entry in one file, update the other in the same PR."
    )


def test_ci_topology_report_changes_trigger_real_ci(ci_doc: dict[str, object], stub_doc: dict[str, object]) -> None:
    """Topology report repairs must not be docs-only skipped.

    The report is generated from workflow YAML. When a workflow change lands
    with stale topology docs, the repair PR must exercise the real CI gate
    again so main gets a fresh green check on the repaired head.
    """
    ci_on = ci_doc.get(True, ci_doc.get("on"))
    assert isinstance(ci_on, dict)

    for event_name in ("push", "pull_request"):
        event = ci_on.get(event_name)
        assert isinstance(event, dict)
        paths_ignore = event.get("paths-ignore")
        assert isinstance(paths_ignore, list)
        assert TOPOLOGY_REPORT_UNIGNORE in paths_ignore, (
            f"ci.yml {event_name}.paths-ignore must unignore {TOPOLOGY_REPORT_PATH!r}. "
            "Otherwise topology repairs can merge without a fresh real CI gate on the repaired head."
        )

    stub_on = stub_doc.get(True, stub_doc.get("on"))
    assert isinstance(stub_on, dict)
    stub_pr = stub_on.get("pull_request")
    assert isinstance(stub_pr, dict)
    stub_paths = stub_pr.get("paths")
    assert isinstance(stub_paths, list)
    assert TOPOLOGY_REPORT_UNIGNORE in stub_paths, (
        "ci-gate-stub.yml must mirror the topology-report unignore so the stub "
        "does not emit CI gate for topology report repairs."
    )


# ---------------------------------------------------------------------------
# merge_group wedge guard: the CI gate roll-up must resolve to SUCCESS on a
# merge_group event, otherwise enabling a GitHub merge queue wedges every
# merge (the queue runs CI on a synthetic merge_group ref and refuses to
# merge anything until `CI gate` reports success on it).
# ---------------------------------------------------------------------------


def _ci_gate_rollup_script(ci_doc: dict[str, object]) -> str:
    """Extract the Python heredoc body from the ci-gate roll-up step.

    The ``ci-gate`` job runs an inline ``python3 - <<'PY' ... PY`` block
    that reads ``results.json`` / ``plan.json`` / ``EVENT_NAME`` and decides
    whether the rolled-up result is a pass. We lift that exact body so the
    test exercises the shipped logic rather than a copy.
    """
    jobs = ci_doc["jobs"]
    assert isinstance(jobs, dict)
    gate = jobs[REQUIRED_JOB_KEY]
    assert isinstance(gate, dict)
    steps = gate["steps"]
    assert isinstance(steps, list)
    run_bodies = [s["run"] for s in steps if isinstance(s, dict) and "run" in s]
    rollup = next((r for r in run_bodies if "results.json" in r and "plan.json" in r), None)
    assert rollup is not None, "could not locate the ci-gate roll-up step `run:` body"
    match = re.search(r"<<'PY'\n(.*?)\n\s*PY\b", rollup, re.DOTALL)
    assert match is not None, "ci-gate roll-up no longer uses a `python3 - <<'PY'` heredoc"
    return textwrap.dedent(match.group(1))


_IRRELEVANT_PLAN = {
    "docs_only": "false",
    "macos_sensitive": "false",
    "rpm_relevant_changed": "false",
    "gate_evasion_relevant": "false",
}


def _run_rollup(
    tmp_path: Path,
    script: str,
    *,
    event: str,
    needs: dict[str, dict[str, str]],
    plan: dict[str, str],
    event_payload: dict[str, object] | None = None,
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "results.json").write_text(json.dumps(needs))
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    payload_path = tmp_path / "event.json"
    if event_payload is None:
        event_payload = {"pull_request": {"labels": []}} if event == "pull_request" else {}
    payload_path.write_text(json.dumps(event_payload))
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={
            "EVENT_NAME": event,
            "GITHUB_EVENT_PATH": str(payload_path),
            "PATH": __import__("os").environ.get("PATH", ""),
        },
        capture_output=True,
        text=True,
        check=False,
    )


# A typical merge_group entry: every required job succeeds except the ones
# whose `if:` excludes merge_group. Under merge_group: the macOS jobs skip
# (both carry `github.event_name != 'merge_group'`), and PR-only jobs skip
# (if: pull_request).
_MERGE_GROUP_NEEDS = {
    "determine-changes": {"result": "success"},
    "repo-hygiene": {"result": "success"},
    "lint": {"result": "success"},
    "spelling": {"result": "success"},
    "actionlint": {"result": "success"},
    "lineage-gate": {"result": "success"},
    "typecheck": {"result": "success"},
    "dead-code": {"result": "success"},
    "dist-size": {"result": "success"},
    "install-smoke-pipx": {"result": "success"},
    "install-smoke-uv": {"result": "success"},
    "property-tests": {"result": "success"},
    "snapshot-tests": {"result": "success"},
    "schemathesis-smoke": {"result": "success"},
    "semgrep": {"result": "success"},
    "bandit": {"result": "success"},
    "pip-audit": {"result": "success"},
    "beartype": {"result": "success"},
    "pyright-strict-zone": {"result": "success"},
    "adapter-integration": {"result": "success"},
    "acp-conformance": {"result": "success"},
    "adapter-integration-macos": {"result": "skipped"},  # if: != merge_group
    "test": {"result": "success"},
    "test-macos": {"result": "skipped"},  # if: != merge_group
}


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_gate_accepts_a_complete_run_and_rejects_each_failed_dependency(
    ci_doc: dict, tmp_path: Path, event: str
) -> None:
    dependencies = ci_doc["jobs"][REQUIRED_JOB_KEY]["needs"]
    assert "proto-drift" in dependencies
    skipped = {"test-macos", "adapter-integration-macos", "install-smoke-rpm", "gate-evasion", "coverage-report"}
    if event == "merge_group":
        skipped.add("plan-affected-tests")
    needs = {job: {"result": "skipped" if job in skipped else "success"} for job in dependencies}
    script = _ci_gate_rollup_script(ci_doc)
    valid = _run_rollup(tmp_path, script, event=event, needs=needs, plan=_IRRELEVANT_PLAN)
    assert valid.returncode == 0, valid.stdout + valid.stderr
    for job in dependencies:
        for result in ("failure", "cancelled"):
            proc = _run_rollup(
                tmp_path, script, event=event, needs=needs | {job: {"result": result}}, plan=_IRRELEVANT_PLAN
            )
            assert proc.returncode == 1 and f"{job}: result={result}" in proc.stdout


@pytest.mark.parametrize("flag", list(_IRRELEVANT_PLAN))
@pytest.mark.parametrize("value", [None, "", "unknown"])
def test_gate_requires_explicit_planner_flags(ci_doc: dict, tmp_path: Path, flag: str, value: str | None) -> None:
    plan = _IRRELEVANT_PLAN.copy()
    if value is None:
        del plan[flag]
    else:
        plan[flag] = value
    proc = _run_rollup(
        tmp_path, _ci_gate_rollup_script(ci_doc), event="merge_group", needs=_MERGE_GROUP_NEEDS, plan=plan
    )
    assert proc.returncode == 1 and flag in proc.stderr


@pytest.mark.parametrize(
    ("event", "job", "rpm_relevant", "expected"),
    [
        ("merge_group", "integration-tests", "false", 0),
        ("pull_request", "integration-tests", "false", 1),
        ("push", "integration-tests", "false", 1),
        ("workflow_dispatch", "integration-tests", "false", 1),
        ("merge_group", "install-smoke-rpm", "true", 1),
    ],
)
def test_docs_only_exception_matches_job_condition(
    ci_doc: dict, tmp_path: Path, event: str, job: str, rpm_relevant: str, expected: int
) -> None:
    plan = _IRRELEVANT_PLAN | {"docs_only": "true", "rpm_relevant_changed": rpm_relevant}
    proc = _run_rollup(
        tmp_path, _ci_gate_rollup_script(ci_doc), event=event, needs={job: {"result": "skipped"}}, plan=plan
    )
    assert proc.returncode == expected, proc.stdout + proc.stderr


@pytest.mark.parametrize("pr", [{}, {"labels": None}, {"labels": [{"name": "MacOS-Needed"}]}])
def test_macos_skip_requires_an_explicit_unlabelled_pr(ci_doc: dict, tmp_path: Path, pr: dict) -> None:
    proc = _run_rollup(
        tmp_path,
        _ci_gate_rollup_script(ci_doc),
        event="pull_request",
        needs={"test-macos": {"result": "skipped"}},
        plan=_IRRELEVANT_PLAN,
        event_payload={"pull_request": pr},
    )
    assert proc.returncode != 0, proc.stdout


def test_ci_gate_rollup_passes_on_merge_group(ci_doc: dict[str, object], tmp_path: Path) -> None:
    """The shipped roll-up must PASS on a merge_group event whose only
    non-success jobs are the ones legitimately skipped under merge_group.

    If this fails, a GitHub merge queue would wedge: every queued entry
    makes test-macos / adapter-integration-macos skip, and an intolerant
    gate reads that as a failure -> nothing merges.
    """
    script = _ci_gate_rollup_script(ci_doc)
    proc = _run_rollup(
        tmp_path,
        script,
        event="merge_group",
        needs=_MERGE_GROUP_NEEDS,
        plan=_IRRELEVANT_PLAN,
    )
    assert proc.returncode == 0, (
        "CI gate roll-up FAILED on a merge_group event -- enabling a merge "
        "queue would wedge all merges.\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_ci_gate_rollup_still_fails_on_real_failure_under_merge_group(
    ci_doc: dict[str, object], tmp_path: Path
) -> None:
    """Tolerance must not become a rubber stamp: a genuine failure (e.g.
    the ubuntu test job) must still fail the gate under merge_group.
    """
    script = _ci_gate_rollup_script(ci_doc)
    needs = dict(_MERGE_GROUP_NEEDS)
    needs["test"] = {"result": "failure"}
    proc = _run_rollup(
        tmp_path,
        script,
        event="merge_group",
        needs=needs,
        plan=_IRRELEVANT_PLAN,
    )
    assert proc.returncode == 1, (
        "CI gate roll-up must FAIL when a real required job fails under "
        f"merge_group.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


@pytest.mark.parametrize(
    ("event", "planner_result", "expected"),
    [
        ("merge_group", "skipped", 0),
        ("push", "skipped", 0),
        ("workflow_dispatch", "skipped", 0),
        ("pull_request", "skipped", 1),
        ("pull_request", "failure", 1),
        ("merge_group", "cancelled", 1),
    ],
)
def test_ci_gate_rollup_accepts_planner_skip_only_outside_pull_requests(
    ci_doc: dict[str, object], tmp_path: Path, event: str, planner_result: str, expected: int
) -> None:
    needs = dict(_MERGE_GROUP_NEEDS)
    needs["plan-affected-tests"] = {"result": planner_result}
    needs["test-macos"] = {"result": "success"}
    needs["adapter-integration-macos"] = {"result": "success"}
    proc = _run_rollup(tmp_path, _ci_gate_rollup_script(ci_doc), needs=needs, event=event, plan=_IRRELEVANT_PLAN)
    assert proc.returncode == expected, proc.stdout + proc.stderr


def test_ci_gate_rollup_passes_on_push(ci_doc: dict[str, object], tmp_path: Path) -> None:
    """Sanity: on a push to main the macOS jobs run (success here) and the
    PR-only jobs skip; the gate passes. Guards against a fix that breaks the
    existing push path.
    """
    script = _ci_gate_rollup_script(ci_doc)
    needs = dict(_MERGE_GROUP_NEEDS)
    needs["test-macos"] = {"result": "success"}
    needs["adapter-integration-macos"] = {"result": "success"}
    proc = _run_rollup(
        tmp_path,
        script,
        event="push",
        needs=needs,
        plan=_IRRELEVANT_PLAN,
    )
    assert proc.returncode == 0, f"CI gate roll-up must pass on push.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


def test_ci_gate_rollup_passes_on_a_macos_sensitive_merge_group(ci_doc: dict[str, object], tmp_path: Path) -> None:
    """A queued group that touches macOS paths must pass too.

    Both macOS jobs carry `github.event_name != 'merge_group'`, so they
    skip on every group -- including one whose combined diff is
    macOS-sensitive. A tolerance still keyed on `macos_sensitive` would
    flag that skip and wedge the queue on exactly the entries that touch
    the platform surface. The post-merge push to `main` re-checks the same
    tree minutes later.
    """
    script = _ci_gate_rollup_script(ci_doc)
    proc = _run_rollup(
        tmp_path,
        script,
        needs=_MERGE_GROUP_NEEDS,
        event="merge_group",
        plan=_IRRELEVANT_PLAN | {"macos_sensitive": "true"},
    )
    assert proc.returncode == 0, (
        "CI gate roll-up FAILED on a macOS-sensitive merge_group -- the queue would wedge on every entry "
        f"that touches a platform path.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_ci_gate_rollup_tolerates_the_macos_shards_skipping_on_a_plain_push(
    ci_doc: dict[str, object], tmp_path: Path
) -> None:
    """`test-macos` skips on a push whose diff is not macOS-sensitive.

    Four sharded macOS runners cannot observe anything on such a push that
    the ubuntu/windows `test` matrix does not already observe on the same
    commit, and ci-macos-nightly.yml re-runs the whole macOS suite daily.
    Pins MACOS_PUSH_GATED: without it every merge to `main` red-gates.
    """
    script = _ci_gate_rollup_script(ci_doc)
    needs = dict(_MERGE_GROUP_NEEDS)
    needs["test-macos"] = {"result": "skipped"}
    needs["adapter-integration-macos"] = {"result": "success"}
    proc = _run_rollup(
        tmp_path,
        script,
        needs=needs,
        event="push",
        plan=_IRRELEVANT_PLAN,
    )
    assert proc.returncode == 0, (
        "CI gate roll-up FAILED to tolerate a test-macos skip on a non-macOS-sensitive push to main."
        f"\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_ci_gate_rollup_fails_when_the_macos_shards_skip_a_macos_sensitive_push(
    ci_doc: dict[str, object], tmp_path: Path
) -> None:
    """The push tolerance must not become a rubber stamp.

    When the planner says the pushed diff touched a macOS-sensitive path,
    `test-macos` has to produce a result. A skip there is the silent hole
    the tolerance must not cover.
    """
    script = _ci_gate_rollup_script(ci_doc)
    needs = dict(_MERGE_GROUP_NEEDS)
    needs["test-macos"] = {"result": "skipped"}
    needs["adapter-integration-macos"] = {"result": "success"}
    proc = _run_rollup(
        tmp_path,
        script,
        needs=needs,
        event="push",
        plan=_IRRELEVANT_PLAN | {"macos_sensitive": "true"},
    )
    assert proc.returncode == 1, (
        "CI gate roll-up must FAIL when test-macos skips on a macOS-sensitive push to main."
        f"\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_ci_gate_rollup_still_requires_adapter_integration_macos_on_push(
    ci_doc: dict[str, object], tmp_path: Path
) -> None:
    """Only the sharded job is push-gated; the short one still runs.

    `adapter-integration-macos` is a single job, so every merged commit
    keeps a macOS signal. It is deliberately absent from MACOS_PUSH_GATED,
    and a skip on push must still fail the gate.
    """
    script = _ci_gate_rollup_script(ci_doc)
    needs = dict(_MERGE_GROUP_NEEDS)
    needs["test-macos"] = {"result": "skipped"}
    needs["adapter-integration-macos"] = {"result": "skipped"}
    proc = _run_rollup(
        tmp_path,
        script,
        needs=needs,
        event="push",
        plan=_IRRELEVANT_PLAN,
    )
    assert proc.returncode == 1, (
        "CI gate roll-up must FAIL when adapter-integration-macos skips on a push to main -- otherwise a "
        f"merged commit can land with no macOS signal at all.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_ci_gate_rollup_tolerates_rpm_smoke_skip_when_diff_is_rpm_irrelevant(
    ci_doc: dict[str, object], tmp_path: Path
) -> None:
    """A `skipped` install-smoke-rpm must not fail the gate on an ordinary diff.

    Pins the RPM_SMOKE_SKIPPABLE tolerance added for #3947: the job may
    skip whenever the planner reports the diff touched none of the RPM
    packaging inputs, the smoke script, or the job's own definition.
    """
    script = _ci_gate_rollup_script(ci_doc)
    needs = dict(_MERGE_GROUP_NEEDS)
    needs["install-smoke-rpm"] = {"result": "skipped"}
    proc = _run_rollup(
        tmp_path,
        script,
        event="merge_group",
        needs=needs,
        plan=_IRRELEVANT_PLAN,
    )
    assert proc.returncode == 0, (
        "CI gate roll-up FAILED to tolerate an install-smoke-rpm skip on an RPM-irrelevant "
        f"diff.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_ci_gate_rollup_fails_when_rpm_smoke_skips_on_an_rpm_relevant_diff(
    ci_doc: dict[str, object], tmp_path: Path
) -> None:
    """The tolerance must not become a rubber stamp for a genuinely relevant diff.

    If the planner reports the diff DID touch RPM packaging (or the job's
    own definition) but install-smoke-rpm still shows `skipped`, that is
    exactly the silent-rejoin failure mode #3947's acceptance criteria
    guards against - the gate must still fail.
    """
    script = _ci_gate_rollup_script(ci_doc)
    needs = dict(_MERGE_GROUP_NEEDS)
    needs["install-smoke-rpm"] = {"result": "skipped"}
    proc = _run_rollup(
        tmp_path,
        script,
        event="merge_group",
        needs=needs,
        plan=_IRRELEVANT_PLAN | {"rpm_relevant_changed": "true"},
    )
    assert proc.returncode == 1, (
        "CI gate roll-up must FAIL when install-smoke-rpm skips while the diff is RPM-relevant "
        f"- otherwise the job could be disabled silently.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


# ---------------------------------------------------------------------------
# Merge-queue required-context coverage (#2966)
#
# Every context branch protection requires on a PR must also be reportable on
# a `merge_group` ref, otherwise the queue waits forever for a check that can
# never publish. See docs/operations/merge-queue.md ::
# "Required-check coverage under `merge_group`".
# ---------------------------------------------------------------------------

# Mirrors the contexts the live branch rules require. Keep in sync with the
# canary's BRANCH_PROTECTION_CONTEXTS_JSON. `quorum` is required by the
# repository ruleset `main-merge-queue` rather than classic branch protection,
# so it does not show up in the branch protection payload, but the merge queue
# waits for it exactly the same way.
BRANCH_PROTECTION_CONTEXTS = (REQUIRED_CONTEXT, "quorum")


def _on(doc: dict[str, object]) -> dict[str, object]:
    # PyYAML 1.1 parses a bare ``on:`` key as the boolean True.
    on = doc.get(True, doc.get("on"))
    assert isinstance(on, dict), "workflow must have an `on:` block"
    return on


# A job publishes a check-run named after itself, but that is not the only
# way to publish a context, and for a required one it is the worse way: the
# check-run inherits the job's fate, so cancelling the job blocks the commit
# permanently and skipping it satisfies the gate without running it
# (#3042, #3154). A job may instead write the context explicitly through the
# Checks API, which is what `scripts/publish_required_check.py` does. Both
# mechanisms count as an emitter here.
_API_PUBLISHER = "publish_required_check.py"
_PUBLISHED_NAME_RE = re.compile(r"--name\s+(?P<name>[\w.-]+)")


def _api_published_contexts(job: dict) -> set[str]:
    """Context names a job writes via the Checks API publisher."""
    names: set[str] = set()
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        run = str(step.get("run") or "")
        if _API_PUBLISHER not in run:
            continue
        names.update(m.group("name") for m in _PUBLISHED_NAME_RE.finditer(run))
    return names


def _merge_group_context_emitters() -> dict[str, list[str]]:
    """Map check-run name -> ``file::job`` for jobs reachable on merge_group."""
    emitters: dict[str, list[str]] = {}
    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            continue
        on = doc.get(True, doc.get("on"))
        if not isinstance(on, dict) or "merge_group" not in on:
            continue
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for key, body in jobs.items():
            if not isinstance(body, dict):
                continue
            # A job gated to some *other* event cannot report on the queue.
            guard = str(body.get("if") or "")
            if "github.event_name != 'merge_group'" in guard:
                continue
            published = _api_published_contexts(body)
            name = body.get("name")
            if name == DRAFT_AWARE_GATE_NAME:
                name = REQUIRED_CONTEXT
            if isinstance(name, str):
                published.add(name)
            for context in published:
                emitters.setdefault(context, []).append(f"{wf_path.name}::{key}")
    return emitters


@pytest.mark.parametrize("context", BRANCH_PROTECTION_CONTEXTS)
def test_required_context_has_a_merge_group_emitter(context: str) -> None:
    """Each PR-required context must be publishable on a merge_group ref."""
    emitters = _merge_group_context_emitters()
    assert context in emitters, (
        f"No workflow publishes the required context {context!r} on a "
        "`merge_group` event. Enabling the merge queue would wedge every merge: "
        "the queue blocks forever on a required check that never reports. Add a "
        "`merge_group:` trigger and either a job whose `name:` resolves to this "
        "context, or a job that publishes it via scripts/publish_required_check.py. "
        f"Contexts currently reachable on merge_group: {sorted(emitters)}"
    )


def test_ci_merge_group_trigger_is_unconditional(ci_doc: dict[str, object]) -> None:
    """`ci.yml`'s merge_group trigger must carry no filters.

    This is what makes ``ci-gate-stub.yml`` safe to leave on ``pull_request``
    only. The stub exists because ci.yml's ``pull_request`` trigger is
    ``paths-ignore``-filtered, so a fully-ignored diff never publishes
    ``CI gate``. ``paths``/``paths-ignore`` are evaluated only for ``push``,
    ``pull_request`` and ``pull_request_target``, so on a merge group ci.yml
    always runs and always publishes the context - no stub needed.

    Adding any filter here (or gating the job on an event) would silently
    wedge the queue for every diff the filter excludes.
    """
    merge_group = _on(ci_doc).get("merge_group")
    assert merge_group in (None, {}), (
        "ci.yml `merge_group:` must stay unconditional (`merge_group: {}`); "
        f"found {merge_group!r}. A filtered merge_group trigger means some "
        "merge groups never publish `CI gate` and sit in the queue forever."
    )


# ---------------------------------------------------------------------------
# Diff-planner correctness on a merge group (#2966)
#
# `determine-changes` decides which downstream jobs may legitimately skip, and
# the `ci-gate` roll-up trusts that decision. On a merge group the ref stacks
# every queued entry on top of `main`, so classifying it with the push
# heuristic (`HEAD~1...HEAD`) reads only the tail commit. A docs-only tail
# would mark the whole group docs-only, skip every Python test job, and let
# `CI gate` report green for a combination that was never built - the exact
# untested-combination hole the queue is meant to close.
#
# These tests execute the shipped classifier, not a copy of it.
# ---------------------------------------------------------------------------

MERGE_GROUP_BASE_REF_EXPR = "github.event.merge_group.base_ref"

_SHELL_TOOLS_PRESENT = shutil.which("bash") is not None and shutil.which("git") is not None
requires_shell_tools = pytest.mark.skipif(
    not _SHELL_TOOLS_PRESENT,
    reason="needs bash and git to execute the shipped classify script",
)


def _classify_script(ci_doc: dict[str, object]) -> str:
    """Extract the `run:` body of the `classify` step in `determine-changes`."""
    jobs = ci_doc["jobs"]
    assert isinstance(jobs, dict)
    planner = jobs["determine-changes"]
    assert isinstance(planner, dict)
    steps = planner["steps"]
    assert isinstance(steps, list)
    for step in steps:
        if isinstance(step, dict) and step.get("id") == "classify":
            run = step.get("run")
            assert isinstance(run, str)
            return run
    raise AssertionError("ci.yml `determine-changes` no longer has a `classify` step")


def _classify_env(ci_doc: dict[str, object]) -> dict[str, str]:
    """The `env:` mapping of the `classify` step."""
    jobs = ci_doc["jobs"]
    assert isinstance(jobs, dict)
    planner = jobs["determine-changes"]
    assert isinstance(planner, dict)
    steps = planner["steps"]
    assert isinstance(steps, list)
    for step in steps:
        if isinstance(step, dict) and step.get("id") == "classify":
            env = step.get("env")
            assert isinstance(env, dict)
            return {str(k): str(v) for k, v in env.items()}
    raise AssertionError("ci.yml `determine-changes` no longer has a `classify` step")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=ci@example.invalid",
            "-c",
            "user.name=ci",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _commit_file(repo: Path, relpath: str, body: str, message: str) -> str:
    target = repo / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    _git(repo, "add", relpath)
    _git(repo, "commit", "-m", message)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return head.stdout.strip()


def _synthetic_merge_group(tmp_path: Path) -> tuple[Path, str, str]:
    """Build a two-entry merge group whose tail entry is docs-only.

    Returns the queue checkout, the batch root, and entry 1's head. ``origin``
    holds ``main`` at the root, the way the target branch looks while the group
    builds. Entry 1 touches a macOS-sensitive Python module; entry 2 touches
    only docs. A planner that reads the tail alone sees a docs-only group, and
    so does one that reads entry 2's ``base_sha``, which the queue sets to
    entry 1's head (#5901).
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "--initial-branch=main")
    root_sha = _commit_file(origin, "README.md", "base\n", "base commit")
    repo = tmp_path / "queue-ref"
    _git(tmp_path, "clone", "--quiet", str(origin), str(repo))
    _git(repo, "checkout", "--quiet", "-b", "gh-readonly-queue/main/pr-2")
    entry_1 = _commit_file(repo, "src/bernstein/core/tunnels/ssh.py", "x = 1\n", "entry 1: tunnels")
    _commit_file(repo, "docs/notes.md", "notes\n", "entry 2: docs only")
    return repo, root_sha, entry_1


def _run_classify(
    repo: Path,
    script: str,
    *,
    event: str,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Run the shipped classify script and return its `GITHUB_OUTPUT` pairs."""
    output_path = repo / "github_output.txt"
    output_path.write_text("", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(repo),
        "EVENT_NAME": event,
        "BASE_REF": "",
        "MERGE_GROUP_BASE_REF": "",
        "MERGE_GROUP_BASE_SHA": "",
        "PUSH_BEFORE_SHA": "",
        "GITHUB_OUTPUT": str(output_path),
    }
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"the classify step must never fail the planner job.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    parsed: dict[str, str] = {}
    for line in output_path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            parsed[key.strip()] = value.strip()
    return parsed


def test_classify_step_reads_the_merge_group_base_ref(ci_doc: dict[str, object]) -> None:
    """The queue's target branch must reach the script through `env:`.

    The batch root is resolved from it. Interpolating it straight into the
    `run:` body would be a template injection surface; reading it from the
    environment keeps the script auditable and testable.
    """
    env = _classify_env(ci_doc)
    assert any(MERGE_GROUP_BASE_REF_EXPR in value for value in env.values()), (
        "the `classify` step must expose `github.event.merge_group.base_ref` via "
        f"`env:`; found {env!r}. Without it the planner cannot resolve the batch root."
    )


def test_classify_step_resolves_the_root_through_merge_base(ci_doc: dict[str, object]) -> None:
    """The merge_group branch diffs from a merge-base, not the payload's base_sha (#5901).

    `base_sha` is the previous entry's head for a stacked entry, so diffing
    from it classifies that entry on its own diff.
    """
    script = _classify_script(ci_doc)
    branch = script.split('elif [ "$EVENT_NAME" = "merge_group" ]; then', 1)[1].split("\n          else\n", 1)[0]
    assert "git merge-base refs/remotes/origin/queue-trunk HEAD" in branch, branch
    assert 'git diff --no-renames --name-only "${ROOT}...HEAD"' in branch, branch
    assert '"${MERGE_GROUP_BASE_SHA}...HEAD"' not in branch, (
        "the merge_group branch must not diff from github.event.merge_group.base_sha"
    )


@requires_shell_tools
def test_planner_classifies_the_whole_merge_group(ci_doc: dict[str, object], tmp_path: Path) -> None:
    """A group whose tail commit is docs-only is still not a docs-only group.

    Entry 1 changes a macOS-sensitive Python module and entry 2 changes only
    docs. The planner must report the union, otherwise every Python test job
    skips and `CI gate` certifies an untested combination.
    """
    repo, root_sha, _ = _synthetic_merge_group(tmp_path)
    outputs = _run_classify(
        repo,
        _classify_script(ci_doc),
        event="merge_group",
        extra_env={"MERGE_GROUP_BASE_REF": "refs/heads/main", "MERGE_GROUP_BASE_SHA": root_sha},
    )
    assert outputs["docs_only"] == "false", (
        "planner reported docs_only=true for a merge group that changes "
        f"src/**.py in an earlier entry; outputs={outputs!r}. Every job in "
        "DOCS_ONLY_SKIPPABLE would skip and the gate would pass regardless."
    )
    assert outputs["python_changed"] == "true", (
        f"planner missed the Python change in the group's first entry; outputs={outputs!r}"
    )
    assert outputs["macos_sensitive"] == "true", (
        "planner missed the macOS-sensitive path in the group's first entry, so "
        f"the queue would not run the macOS cells for it; outputs={outputs!r}"
    )


@requires_shell_tools
def test_a_stacked_docs_only_entry_does_not_skip_python_tests(ci_doc: dict[str, object], tmp_path: Path) -> None:
    """Entry 2's payload base_sha is entry 1's head; the planner still sees entry 1 (#5901).

    This is the queue's real shape for a stacked entry. Diffing from
    `base_sha` would read only the docs commit and skip every Python job for
    a combination that changes Python.
    """
    repo, _, entry_1 = _synthetic_merge_group(tmp_path)
    outputs = _run_classify(
        repo,
        _classify_script(ci_doc),
        event="merge_group",
        extra_env={"MERGE_GROUP_BASE_REF": "refs/heads/main", "MERGE_GROUP_BASE_SHA": entry_1},
    )
    assert outputs["docs_only"] == "false", (
        f"a stacked docs-only entry behind a Python change read as docs-only; outputs={outputs!r}"
    )
    assert outputs["python_changed"] == "true", outputs


@requires_shell_tools
def test_the_root_does_not_move_when_an_entry_lands_on_main(ci_doc: dict[str, object], tmp_path: Path) -> None:
    """Every job of one run must classify against the same commit.

    The queue squashes, so the commit entry 1 lands as on `main` is a new
    commit, never an ancestor of the queue head. A planner job that starts
    after that landing must resolve the same root as one that started before.
    """
    repo, _, entry_1 = _synthetic_merge_group(tmp_path)
    script = _classify_script(ci_doc)
    env = {"MERGE_GROUP_BASE_REF": "refs/heads/main", "MERGE_GROUP_BASE_SHA": entry_1}
    before = _run_classify(repo, script, event="merge_group", extra_env=env)
    _commit_file(tmp_path / "origin", "src/bernstein/core/tunnels/ssh.py", "x = 1\n", "entry 1 (squashed)")
    after = _run_classify(repo, script, event="merge_group", extra_env=env)
    assert before == after, f"classification moved when entry 1 landed: {before!r} -> {after!r}"
    assert after["docs_only"] == "false", after


@requires_shell_tools
def test_tail_only_classification_would_have_missed_it(ci_doc: dict[str, object], tmp_path: Path) -> None:
    """Pin down why the base SHA is needed rather than `HEAD~1`.

    The same tree classified from the tail commit alone reads as docs-only.
    This is correct for a single-commit push to `main` and wrong for a merge
    group; the test exists so a future simplification back to one shared
    heuristic fails loudly instead of silently skipping the test suite.
    """
    repo, _, _ = _synthetic_merge_group(tmp_path)
    outputs = _run_classify(repo, _classify_script(ci_doc), event="push")
    assert outputs["docs_only"] == "true", (
        "expected the tail-only (push) heuristic to see just the docs commit; "
        f"outputs={outputs!r}. If this changed, revisit the merge_group branch."
    )


@requires_shell_tools
@pytest.mark.parametrize(
    "extra_env",
    [
        pytest.param({}, id="no-base-ref"),
        pytest.param({"MERGE_GROUP_BASE_REF": "refs/heads/no-such-branch"}, id="unresolvable-trunk"),
    ],
)
def test_planner_fails_safe_when_the_group_base_is_missing(
    ci_doc: dict[str, object], tmp_path: Path, extra_env: dict[str, str]
) -> None:
    """No batch root must widen the classification, never narrow it.

    A missing or unresolvable root is an infrastructure problem. Skipping test
    jobs because of one would let the queue merge an unvalidated combination,
    so the planner has to fall back to "everything changed". It does not fall
    back to `base_sha` either: for a stacked entry that is the very diff #5901
    is about.
    """
    repo, _, entry_1 = _synthetic_merge_group(tmp_path)
    outputs = _run_classify(
        repo,
        _classify_script(ci_doc),
        event="merge_group",
        extra_env={"MERGE_GROUP_BASE_SHA": entry_1, **extra_env},
    )
    assert outputs["docs_only"] == "false", (
        f"planner must not report docs_only on an unresolvable base; outputs={outputs!r}"
    )
    for key in (
        "python_changed",
        "tests_changed",
        "gha_workflows_changed",
        "macos_sensitive",
        "rpm_relevant_changed",
        "gate_evasion_relevant",
    ):
        assert outputs[key] == "true", (
            f"fail-safe classification must set {key}=true so no job skips; outputs={outputs!r}"
        )


@requires_shell_tools
def test_planner_fails_safe_when_the_trunk_shares_no_history(ci_doc: dict[str, object], tmp_path: Path) -> None:
    """The fetch succeeds and merge-base finds nothing: still fail closed.

    The case the two params above do not reach. A trunk with unrelated history (or a clone too
    shallow to reach the common ancestor) fetches cleanly, so only the empty merge-base can say the
    root is unknown. It must widen the classification like any other unresolved root.
    """
    repo, _, entry_1 = _synthetic_merge_group(tmp_path)
    origin = tmp_path / "origin"
    _git(origin, "checkout", "--quiet", "--orphan", "unrelated")
    _git(origin, "rm", "-rf", "--quiet", ".")
    _commit_file(origin, "OTHER.md", "other\n", "unrelated root")
    outputs = _run_classify(
        repo,
        _classify_script(ci_doc),
        event="merge_group",
        extra_env={"MERGE_GROUP_BASE_SHA": entry_1, "MERGE_GROUP_BASE_REF": "refs/heads/unrelated"},
    )
    assert outputs["docs_only"] == "false", f"an empty merge-base must not narrow; outputs={outputs!r}"
    for key in ("python_changed", "tests_changed", "gate_evasion_relevant"):
        assert outputs[key] == "true", f"fail-safe must set {key}=true; outputs={outputs!r}"


# ---------------------------------------------------------------------------
# install-smoke-rpm path gating (#3947): the planner must flag exactly the
# paths that job exercises, and nothing else, or it either silently rejoins
# the every-merge path (too broad) or stops catching real spec/script
# regressions (too narrow).
# ---------------------------------------------------------------------------


@requires_shell_tools
@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_planner_classifies_both_paths_of_a_rename(ci_doc: dict, tmp_path: Path, event: str) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "--initial-branch=main")
    source = "src/bernstein/core/tunnels/old.py"
    base = _commit_file(origin, source, "sample = 1\n", "base")
    repo = tmp_path / "checkout"
    _git(tmp_path, "clone", "--quiet", str(origin), str(repo))
    (repo / "docs").mkdir()
    _git(repo, "mv", source, "docs/old.md")
    _git(repo, "commit", "-m", "move sample to docs")
    outputs = _run_classify(
        repo,
        _classify_script(ci_doc),
        event=event,
        extra_env={"BASE_REF": "main", "MERGE_GROUP_BASE_REF": "refs/heads/main", "MERGE_GROUP_BASE_SHA": base},
    )
    assert outputs["docs_only"] == "false"
    assert outputs["macos_sensitive"] == "true"
    assert outputs["python_changed"] == "true"


def _repo_with_one_change(tmp_path: Path, relpath: str) -> Path:
    """A two-commit repo: a base commit, then one commit touching `relpath`."""
    repo = tmp_path / "rpm-gate-repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _commit_file(repo, "README.md", "base\n", "base commit")
    _commit_file(repo, relpath, "changed\n", f"touch {relpath}")
    return repo


@requires_shell_tools
@pytest.mark.parametrize(
    "relpath",
    [
        "packaging/rpm/bernstein.spec",
        "packaging/rpm/new-file.txt",
        "scripts/rpm_install_smoke.sh",
        ".github/workflows/ci.yml",
    ],
)
def test_planner_flags_rpm_relevant_paths(ci_doc: dict[str, object], tmp_path: Path, relpath: str) -> None:
    """Each path install-smoke-rpm exercises must set rpm_relevant_changed=true."""
    repo = _repo_with_one_change(tmp_path, relpath)
    outputs = _run_classify(repo, _classify_script(ci_doc), event="push")
    assert outputs["rpm_relevant_changed"] == "true", (
        f"changing {relpath} must set rpm_relevant_changed=true; outputs={outputs!r}"
    )


@requires_shell_tools
def test_planner_runs_all_checks_for_a_git_quoted_path(ci_doc: dict, tmp_path: Path) -> None:
    repo = _repo_with_one_change(tmp_path, "docs/café.md")
    _git(repo, "config", "core.quotePath", "true")
    outputs = _run_classify(repo, _classify_script(ci_doc), event="push")
    assert outputs["docs_only"] == "false"
    assert {value for key, value in outputs.items() if key != "docs_only"} == {"true"}


@requires_shell_tools
def test_planner_does_not_flag_an_ordinary_source_change_as_rpm_relevant(
    ci_doc: dict[str, object], tmp_path: Path
) -> None:
    """The common case: install-smoke-rpm must skip a plain src/ change.

    This is the defect #3947 reports - before the fix, install-smoke-rpm ran
    (and could red-gate the PR) on every such diff even though it cannot
    regress a check against the previously released package.
    """
    repo = _repo_with_one_change(tmp_path, "src/bernstein/core/defaults.py")
    outputs = _run_classify(repo, _classify_script(ci_doc), event="push")
    assert outputs["rpm_relevant_changed"] == "false", (
        f"an ordinary src/ change must not set rpm_relevant_changed; outputs={outputs!r}"
    )
    assert outputs["python_changed"] == "true", f"sanity check on the same diff: outputs={outputs!r}"


@requires_shell_tools
def test_planner_does_not_flag_an_unrelated_workflow_change_as_rpm_relevant(
    ci_doc: dict[str, object], tmp_path: Path
) -> None:
    """A change to a different workflow file must not trigger the RPM job.

    Only ci.yml carries install-smoke-rpm's own definition; every other
    workflow file (including install-smoke-rpm-nightly.yml, its scheduled
    counterpart) is irrelevant to it.
    """
    repo = _repo_with_one_change(tmp_path, ".github/workflows/typecheck-ts.yml")
    outputs = _run_classify(repo, _classify_script(ci_doc), event="push")
    assert outputs["rpm_relevant_changed"] == "false", (
        f"an unrelated workflow file must not set rpm_relevant_changed; outputs={outputs!r}"
    )
    assert outputs["gha_workflows_changed"] == "true", f"sanity check on the same diff: outputs={outputs!r}"
