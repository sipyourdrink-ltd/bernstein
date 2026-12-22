"""The admission policy judges the base URL that aider receives from the host."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import yaml
from bernstein.core.models import Task
from bernstein.core.spawner import AgentSpawner

from bernstein.adapters.aider import AiderAdapter
from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.core.agents.spawner_core import SpawnError

if TYPE_CHECKING:
    from pathlib import Path

_DENIED = "https://blocked.example/v1"


class _Aider(AiderAdapter):
    """Real endpoint reporting; records launches instead of starting aider."""

    launches: int = 0

    def spawn(self, **kwargs: Any) -> SpawnResult:  # type: ignore[override]
        self.launches += 1
        return SpawnResult(pid=42, log_path=kwargs["workdir"] / "agent.log")


_Aider.spawn.__signature__ = inspect.signature(AiderAdapter.spawn)  # type: ignore[attr-defined]


class _Other(CLIAdapter):
    def name(self) -> str:
        return "other"

    def spawn(self, **kwargs: Any) -> SpawnResult:  # type: ignore[override]
        raise AssertionError("not the selected adapter")


def _spawner(tmp_path: Path, adapter: CLIAdapter, rules: list[dict[str, object]]) -> AgentSpawner:
    (tmp_path / "bernstein.yaml").write_text(yaml.safe_dump({"admission": {"rules": rules}}), encoding="utf-8")
    return AgentSpawner(
        adapter=adapter, templates_dir=tmp_path / "templates", workdir=tmp_path, default_model="mock-model"
    )


def _task() -> Task:
    return Task(id="T-1", title="Work", description="Do it.", role="backend")


_DENY = [
    {"id": "no-blocked", "effect": "deny", "endpoints": ["https://blocked.example/*"]},
    {"id": "aider", "effect": "allow", "adapters": ["*"]},
]


@pytest.fixture(autouse=True)
def _no_host_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)


@pytest.mark.parametrize("variable", ["OPENAI_API_BASE", "OPENAI_BASE_URL"])
@pytest.mark.parametrize("resume", [False, True])
def test_denied_endpoint_refuses_the_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, resume: bool
) -> None:
    monkeypatch.setenv(variable, _DENIED)
    adapter = _Aider()
    spawner = _spawner(tmp_path, adapter, _DENY)

    with pytest.raises(SpawnError, match="no-blocked"):
        if resume:
            spawner.spawn_for_resume([_task()], worktree_path=tmp_path, changed_files=[])
        else:
            spawner.spawn_for_tasks([_task()])

    assert adapter.launches == 0


@pytest.mark.parametrize("resume", [False, True])
def test_admitted_endpoint_is_recorded_without_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    monkeypatch.setenv("OPENAI_API_BASE", "https://user:pw@gateway.example/v1")
    adapter = _Aider()
    spawner = _spawner(tmp_path, adapter, [{"id": "gw", "effect": "allow", "endpoints": ["https://gateway.example/*"]}])

    if resume:
        session = spawner.spawn_for_resume([_task()], worktree_path=tmp_path, changed_files=[])
    else:
        session = spawner.spawn_for_tasks([_task()])

    assert adapter.launches == 1
    assert session.endpoint_base_url == "https://gateway.example/v1"


def test_denied_endpoint_refuses_when_aider_is_not_the_run_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_BASE", _DENIED)
    adapter = _Aider()
    spawner = _spawner(tmp_path, _Other(), _DENY)
    spawner._adapter_cache["aider"] = adapter

    with (
        patch.object(spawner, "_infer_adapter_name_for_provider", return_value="aider"),
        pytest.raises(SpawnError, match="no-blocked"),
    ):
        spawner.spawn_for_tasks([_task()])

    assert adapter.launches == 0
