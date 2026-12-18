"""The build chip in the GUI sidebar names the exact commit the server runs."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import bernstein.gui as gui
from bernstein.gui import mount

_SHA = "0123456789abcdef0123456789abcdef01234567"


def _meta_commit() -> str:
    app = FastAPI()
    mount(app)
    return TestClient(app).get("/api/v1/gui-meta").json()["commit"]


def test_stamped_build_sha_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BERNSTEIN_BUILD_SHA", _SHA.upper())
    assert _meta_commit() == _SHA


@pytest.mark.parametrize("value", ["", "unknown", "main", "zzzzzzz", "abc", "0" * 41])
def test_malformed_stamp_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str) -> None:
    # With no checkout around the package, a malformed stamp falls through to "unknown".
    monkeypatch.setenv("BERNSTEIN_BUILD_SHA", value)
    fake_init = tmp_path / "site-packages" / "lib" / "bernstein" / "gui" / "__init__.py"
    monkeypatch.setattr(gui, "__file__", str(fake_init))
    assert gui._git_sha() == "unknown"


def test_installed_package_does_not_report_an_unrelated_repo_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # parents[3] of an installed package is a site-packages ancestor; even if it
    # is inside some git repository, that repository's HEAD is not this build.
    monkeypatch.delenv("BERNSTEIN_BUILD_SHA", raising=False)
    fake_init = tmp_path / "venv" / "lib" / "bernstein" / "gui" / "__init__.py"
    monkeypatch.setattr(gui, "__file__", str(fake_init))

    # git would answer with the HEAD of whatever repository encloses the venv.
    unrelated_head = "f" * 40
    monkeypatch.setattr("subprocess.check_output", lambda *_a, **_k: f"{unrelated_head}\n")
    assert gui._git_sha() == "unknown"


def test_source_checkout_reports_git_head(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("BERNSTEIN_BUILD_SHA", raising=False)
    fake_init = tmp_path / "src" / "bernstein" / "gui" / "__init__.py"
    fake_init.parent.mkdir(parents=True)
    monkeypatch.setattr(gui, "__file__", str(fake_init))
    monkeypatch.setattr("subprocess.check_output", lambda *_a, **_k: f"{_SHA}\n")
    assert gui._git_sha() == _SHA
