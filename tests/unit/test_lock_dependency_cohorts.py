"""OpenTelemetry compatibility in the lockfile and fresh installs."""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement


def test_locked_otel_sdk_and_api_satisfy_the_exact_release_dependency() -> None:
    """The SDK METADATA pins API to its own release; audit alone misses mismatch."""
    lock = tomllib.loads((Path(__file__).resolve().parents[2] / "uv.lock").read_text(encoding="utf-8"))
    packages = {package["name"]: package for package in lock["package"]}
    assert packages["opentelemetry-sdk"]["version"] == packages["opentelemetry-api"]["version"], (
        "opentelemetry-sdk requires the same exact opentelemetry-api release"
    )


def test_fresh_installs_exclude_the_broken_fastapi_logger_pair() -> None:
    """FastAPI 0.165.1 passes positional arguments that OTel 1.46.0 rejects (#8280)."""
    project = tomllib.loads((Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = {req.name: req.specifier for req in map(Requirement, project["project"]["dependencies"])}
    assert not ("0.165.1" in requirements["fastapi"] and "1.46.0" in requirements["opentelemetry-api"]), (
        "This pair returns HTTP 500 on a health request with native logging enabled"
    )
