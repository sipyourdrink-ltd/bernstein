"""The demo container is reachable by its edge, and by nothing else.

``bernstein run`` binds the task server to 127.0.0.1 unless
``BERNSTEIN_BIND_HOST`` says otherwise. The edge proxies to
``bernstein-demo:8052`` over the ``bernstein-demo-internal`` network, so a
loopback-only server turns the public demo into a 502 while the container's own
healthcheck, which runs inside it, stays green. That is how the first live
build of this demo failed in rehearsal.

Binding every interface inside the container is only safe because the host port
is published on loopback and no provider credential is in reach, so those two
are held here as well.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_COMPOSE = Path(__file__).resolve().parents[2] / "docker" / "demo-ui" / "compose.yaml"


@pytest.fixture(scope="module")
def service() -> dict[str, Any]:
    document = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    return document["services"]["bernstein-demo"]


def test_task_server_binds_every_interface_so_the_edge_can_reach_it(service: dict[str, Any]) -> None:
    assert service["environment"].get("BERNSTEIN_BIND_HOST") == "0.0.0.0"


def test_host_port_is_published_on_loopback_only(service: dict[str, Any]) -> None:
    # The server listens on every interface inside the container, so a port
    # published without a host address would put it on the public interface,
    # around the edge's allowlist.
    assert service["ports"], "the update script probes the published port"
    for mapping in service["ports"]:
        assert str(mapping).startswith("127.0.0.1:"), mapping


def test_workspace_leaves_the_orchestrators_spawn_floor_free(service: dict[str, Any]) -> None:
    # The orchestrator refuses to spawn an agent while less than the floor is
    # free on the workspace filesystem; a tmpfs at or below it fails every task
    # with "Disk space critical" while the server stays healthy.
    from bernstein.core.defaults import SPAWN

    entry = next(item for item in service["tmpfs"] if str(item).startswith("/workspace:"))
    size = next(opt.split("=", 1)[1] for opt in str(entry).split(":", 1)[1].split(",") if opt.startswith("size="))
    units = {"k": 1024, "m": 1024**2, "g": 1024**3}
    size_gib = int(size[:-1]) * units[size[-1].lower()] / 1024**3
    # Half a GiB of headroom above the floor for the project, worktrees and logs.
    assert size_gib >= SPAWN.disk_free_threshold_gb + 0.5, f"/workspace is {size_gib} GiB"


def test_mock_agents_do_not_fail_so_the_board_never_idles(service: dict[str, Any]) -> None:
    # The orchestrator stops spawning on an adapter for a cooldown after one of
    # its agents fails. The demo runs a single adapter, so a simulated failure
    # leaves tasks open and no agent running until the cooldown ends.
    from bernstein.core.defaults import SPAWN

    assert SPAWN.spawn_failure_cooldown_s >= 60, "if the cooldown is short now, this pin can go"
    assert float(service["environment"]["BERNSTEIN_MOCK_FAIL_RATE"]) == 0.0


def test_supervisor_defaults_to_agents_that_do_not_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    monkeypatch.delenv("BERNSTEIN_MOCK_FAIL_RATE", raising=False)
    path = _COMPOSE.parent / "demo_supervisor.py"
    spec = importlib.util.spec_from_file_location("demo_supervisor_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._env()["BERNSTEIN_MOCK_FAIL_RATE"] == "0"


@pytest.mark.parametrize("source", ["compose", "supervisor"])
def test_demo_tasks_span_two_agent_refreshes(
    source: str, service: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Leave time for two 30-second refreshes even if the first one arrives late.
    if source == "compose":
        env = service["environment"]
    else:
        import runpy

        monkeypatch.delenv("BERNSTEIN_MOCK_IDLE_MIN_S", raising=False)
        monkeypatch.delenv("BERNSTEIN_MOCK_IDLE_MAX_S", raising=False)
        env = runpy.run_path(str(_COMPOSE.parent / "demo_supervisor.py"))["_env"]()
    assert 65 <= int(env["BERNSTEIN_MOCK_IDLE_MIN_S"]) <= int(env["BERNSTEIN_MOCK_IDLE_MAX_S"])


def test_container_is_given_no_credential(service: dict[str, Any]) -> None:
    secret_like = [
        name
        for name in service["environment"]
        if any(w in name.upper() for w in ("KEY", "TOKEN", "SECRET", "PASSWORD"))
    ]
    assert not secret_like, f"the demo runs on the mock adapter and must hold no credential: {secret_like}"
