"""Read-only mode with an in-deployment writer.

The public live demo runs its own orchestrator against a read-only server.
``ReadOnlyMiddleware`` lets a write through only when it carries exactly the
configured writer token; everything else stays a 405, and a missing or empty
token configuration changes nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bernstein.core.server.server_middleware import ReadOnlyMiddleware

if TYPE_CHECKING:
    from pathlib import Path

_TOKEN = "writer-token-0123456789abcdef"


def _client(writer_token: str | None) -> TestClient:
    app = FastAPI()

    @app.get("/read")
    def read() -> dict[str, bool]:
        return {"ok": True}

    @app.api_route("/write", methods=["POST", "PUT", "PATCH", "DELETE"])
    def write() -> dict[str, bool]:
        return {"wrote": True}

    app.add_middleware(ReadOnlyMiddleware, writer_token=writer_token)
    return TestClient(app)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_reads_always_pass() -> None:
    client = _client(_TOKEN)

    assert client.get("/read").status_code == 200
    # OPTIONS is not a write: the route may still refuse it (no such route
    # here), but never with the read-only guard's message.
    assert client.options("/read").json().get("detail") != "Server is in read-only mode"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_anonymous_writes_are_refused(method: str) -> None:
    response = _client(_TOKEN).request(method, "/write")

    assert response.status_code == 405
    assert response.json() == {"detail": "Server is in read-only mode"}


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_the_writer_token_lets_a_write_through(method: str) -> None:
    response = _client(_TOKEN).request(method, "/write", headers=_bearer(_TOKEN))

    assert response.status_code == 200
    assert response.json() == {"wrote": True}


@pytest.mark.parametrize(
    "headers",
    [
        _bearer("x" * len(_TOKEN)),  # same length, wrong value
        _bearer(_TOKEN[:-1]),  # prefix of the token
        _bearer(_TOKEN + "x"),  # token plus a suffix
        _bearer(""),  # empty bearer
        {"Authorization": _TOKEN},  # no scheme
        {"Authorization": f"Basic {_TOKEN}"},  # wrong scheme
        {"X-Api-Key": _TOKEN},  # right value, wrong header
    ],
)
def test_anything_but_the_exact_bearer_token_is_refused(headers: dict[str, str]) -> None:
    assert _client(_TOKEN).post("/write", headers=headers).status_code == 405


@pytest.mark.parametrize("configured", [None, ""])
def test_without_a_configured_token_nothing_bypasses(configured: str | None) -> None:
    client = _client(configured)

    assert client.post("/write").status_code == 405
    assert client.post("/write", headers=_bearer("")).status_code == 405
    assert client.post("/write", headers=_bearer("anything")).status_code == 405


def test_create_app_hands_the_token_to_the_middleware(tmp_path: Path) -> None:
    from bernstein.core.server import create_app

    app = create_app(jsonl_path=tmp_path / "tasks.jsonl", readonly=True, readonly_writer_token=_TOKEN)

    guards = [m for m in app.user_middleware if m.cls is ReadOnlyMiddleware]
    assert len(guards) == 1
    assert guards[0].kwargs == {"writer_token": _TOKEN}


def test_create_app_ignores_the_token_unless_readonly(tmp_path: Path) -> None:
    from bernstein.core.server import create_app

    app = create_app(jsonl_path=tmp_path / "tasks.jsonl", readonly=False, readonly_writer_token=_TOKEN)

    assert not [m for m in app.user_middleware if m.cls is ReadOnlyMiddleware]
