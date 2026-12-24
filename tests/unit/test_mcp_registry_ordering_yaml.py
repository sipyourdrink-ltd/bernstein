"""The MCP registry listing is submitted after both artifacts it names exist.

The PyPI package and the GHCR image come from separate workflows, and each can
wait for an approval, so either may land last. The listing used to be tied to
the PyPI upload alone: when the image was not there yet, the job skipped the
submission and still ended green, and nothing submitted it later.

These tests run the real step scripts with stand-ins for ``curl`` and ``gh``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

yaml = pytest.importorskip("yaml")
WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

READINESS_JOB = "registry-readiness"
LISTING_JOB = "publish-mcp-registry"
REQUEST_JOB = "request-registry-listing"

_FAKE_CURL = """#!/bin/sh
echo "$*" >> "$CURL_LOG"
case "$*" in
  *"/token?"*) printf '{"token":"t"}' ;;
  *"/manifests/"*) printf '%s' "$IMAGE_STATUS" ;;
  *"//pypi.org/"*) printf '%s' "$PYPI_STATUS" ;;
  *) exit 64 ;;
esac
"""
_FAKE_GH = '#!/bin/sh\nprintf "%s\\n" "$@" > "$GH_LOG"\nexit "$GH_EXIT"\n'


def _jobs(workflow: str) -> dict[str, dict[str, Any]]:
    loaded = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return cast("dict[str, dict[str, Any]]", loaded["jobs"])


def _only_run_step(job: dict[str, Any]) -> dict[str, Any]:
    steps = [step for step in job["steps"] if "run" in step]
    assert len(steps) == 1
    return cast("dict[str, Any]", steps[0])


def _run(tmp_path: Path, step: dict[str, Any], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if bash is None or os.name == "nt":
        pytest.skip("the workflow steps run under bash on Linux")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("curl", _FAKE_CURL), ("gh", _FAKE_GH)):
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o700)
    (tmp_path / "output").touch()
    return subprocess.run(
        [bash, "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CURL_LOG": str(tmp_path / "curl.log"),
            "GH_LOG": str(tmp_path / "gh.log"),
            "GH_EXIT": "0",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "IMAGE_WAIT_SECONDS": "0",
            "PYPI_WAIT_SECONDS": "0",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _check_readiness(
    tmp_path: Path, *, image: str, pypi: str, registry_only: bool
) -> tuple[subprocess.CompletedProcess[str], str]:
    packages = [
        {"registryType": "pypi", "identifier": "bernstein", "version": "9.8.7"},
        {"registryType": "oci", "identifier": "ghcr.io/example/bernstein:9.8.7"},
    ]
    (tmp_path / "server.json").write_text(json.dumps({"version": "9.8.7", "packages": packages}), encoding="utf-8")
    result = _run(
        tmp_path,
        _only_run_step(_jobs("publish.yml")[READINESS_JOB]),
        {"IMAGE_STATUS": image, "PYPI_STATUS": pypi, "REGISTRY_ONLY": str(registry_only).lower()},
    )
    return result, (tmp_path / "output").read_text(encoding="utf-8").strip()


@pytest.mark.parametrize("registry_only", [False, True])
def test_listing_is_ready_when_both_artifacts_exist(tmp_path: Path, registry_only: bool) -> None:
    result, output = _check_readiness(tmp_path, image="200", pypi="200", registry_only=registry_only)
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == "ready=true"
    requested = (tmp_path / "curl.log").read_text(encoding="utf-8")
    assert "https://ghcr.io/v2/example/bernstein/manifests/9.8.7" in requested
    assert "https://pypi.org/pypi/bernstein/9.8.7/json" in requested


def test_tag_release_leaves_the_listing_to_the_docker_workflow(tmp_path: Path) -> None:
    result, output = _check_readiness(tmp_path, image="404", pypi="200", registry_only=False)
    assert result.returncode == 0
    assert output == "ready=false"
    assert "::notice::" in result.stdout
    assert "publish-docker.yml" in result.stdout


@pytest.mark.parametrize(
    ("image", "pypi", "registry_only"),
    [
        ("404", "200", True),
        ("200", "404", True),
        ("200", "404", False),
        # An unreadable registry says nothing about the image.
        ("503", "200", False),
        ("000", "200", False),
    ],
)
def test_missing_or_unreadable_artifact_fails_the_run(
    tmp_path: Path, image: str, pypi: str, registry_only: bool
) -> None:
    result, output = _check_readiness(tmp_path, image=image, pypi=pypi, registry_only=registry_only)
    assert result.returncode == 1
    assert output == ""
    assert "::error::" in result.stdout


def test_listing_job_runs_only_when_ready_and_cannot_fail_quietly() -> None:
    jobs = _jobs("publish.yml")
    listing = jobs[LISTING_JOB]
    assert set(listing["needs"]) == {"trusted-source", READINESS_JOB}
    assert f"needs.{READINESS_JOB}.result == 'success'" in listing["if"]
    assert f"needs.{READINESS_JOB}.outputs.ready == 'true'" in listing["if"]
    assert jobs[READINESS_JOB]["outputs"] == {"ready": "${{ steps.artifacts.outputs.ready }}"}
    assert "inputs.registry_only" in jobs[READINESS_JOB]["if"]
    for node in (listing, jobs[READINESS_JOB], *listing["steps"], *jobs[READINESS_JOB]["steps"]):
        assert not node.get("continue-on-error", False)
    publish = next(step for step in listing["steps"] if step.get("name") == "Publish server.json")
    assert "if" not in publish


def test_a_registry_only_run_survives_the_skipped_jobs_above_it() -> None:
    """Without ``always()`` the skipped PyPI job would skip both, in a green run."""
    jobs = _jobs("publish.yml")
    assert "!inputs.registry_only" in jobs["test"]["if"]
    for name in (READINESS_JOB, LISTING_JOB):
        assert jobs[name]["if"].startswith("always() && ")


def test_a_tag_release_checks_readiness_after_the_pypi_upload() -> None:
    """Without the dependency the upload's result reads as empty and both jobs skip."""
    readiness = _jobs("publish.yml")[READINESS_JOB]
    assert set(readiness["needs"]) == {"trusted-source", "publish"}
    assert "(inputs.registry_only || needs.publish.result == 'success')" in readiness["if"]


def test_the_step_scripts_get_the_release_they_run_for() -> None:
    readiness = _jobs("publish.yml")[READINESS_JOB]
    env = _only_run_step(readiness)["env"]
    # The input is empty on a tag push, so it needs an explicit fallback.
    assert env["REGISTRY_ONLY"] == "${{ inputs.registry_only || false }}"
    assert env["IMAGE_WAIT_SECONDS"] == "${{ inputs.registry_only && '300' || '60' }}"
    assert 300 + int(env["PYPI_WAIT_SECONDS"]) < readiness["timeout-minutes"] * 60

    request = _jobs("publish-docker.yml")[REQUEST_JOB]
    env = _only_run_step(request)["env"]
    assert env["TAG"] == "${{ inputs.tag || github.event.release.tag_name || github.ref_name }}"
    assert env["GH_REPO"] == "${{ github.repository }}"
    assert int(env["PYPI_WAIT_SECONDS"]) < request["timeout-minutes"] * 60


def test_readiness_is_checked_before_anyone_is_asked_to_approve() -> None:
    jobs = _jobs("publish.yml")
    assert "environment" not in jobs[READINESS_JOB]
    assert jobs[LISTING_JOB]["environment"] == "release-channels"


def _request_listing(tmp_path: Path, *, tag: str, pypi: str, gh_exit: int = 0) -> subprocess.CompletedProcess[str]:
    step = _only_run_step(_jobs("publish-docker.yml")[REQUEST_JOB])
    return _run(tmp_path, step, {"TAG": tag, "PYPI_STATUS": pypi, "GH_EXIT": str(gh_exit)})


@pytest.mark.parametrize("gh_exit", [0, 17])
def test_docker_workflow_requests_the_listing_once_the_package_is_live(tmp_path: Path, gh_exit: int) -> None:
    result = _request_listing(tmp_path, tag="v9.8.7", pypi="200", gh_exit=gh_exit)
    assert result.returncode == gh_exit
    assert "https://pypi.org/pypi/bernstein/9.8.7/json" in (tmp_path / "curl.log").read_text(encoding="utf-8")
    assert (tmp_path / "gh.log").read_text(encoding="utf-8").splitlines() == [
        "workflow",
        "run",
        "publish.yml",
        "--ref",
        "main",
        "-f",
        "tag=v9.8.7",
        "-f",
        "registry_only=true",
    ]


@pytest.mark.parametrize(
    ("tag", "pypi", "expected_exit"),
    [
        ("v9.8.7", "404", 0),  # publish.yml submits the listing after the upload
        ("main", "200", 0),  # a manual build of a branch has no listing
        ("v9.8.7", "503", 1),  # unreadable is not the same as absent
    ],
)
def test_docker_workflow_does_not_request_a_listing_it_should_not(
    tmp_path: Path, tag: str, pypi: str, expected_exit: int
) -> None:
    result = _request_listing(tmp_path, tag=tag, pypi=pypi)
    assert result.returncode == expected_exit
    assert not (tmp_path / "gh.log").exists()


def test_listing_request_follows_the_image_push_with_dispatch_rights_only() -> None:
    job = _jobs("publish-docker.yml")[REQUEST_JOB]
    assert job["needs"] == "publish"
    assert "if" not in job
    assert not job.get("continue-on-error", False)
    assert job["permissions"] == {"actions": "write"}
    assert not any("checkout@" in step.get("uses", "") for step in job["steps"])
    inputs = yaml.safe_load((WORKFLOWS / "publish.yml").read_text(encoding="utf-8"))
    triggers = inputs.get("on", inputs.get(True))
    assert {"tag", "registry_only"} <= set(triggers["workflow_dispatch"]["inputs"])
