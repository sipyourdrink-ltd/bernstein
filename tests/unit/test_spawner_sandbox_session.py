"""Unit tests for AgentSpawner sandbox-session routing (oai-002 phase 2).

Issue #2162 extends the seam with per-spawn sessions (backend + manifest
factory wiring), result sync-back, audit events, and the task-server
reachability probe; those paths are covered here with mocked sessions.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import subprocess
import tarfile
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import httpx
import pytest
from bernstein.core.models import AgentSession, IsolationMode, ModelConfig, OrchestratorConfig
from bernstein.core.spawner import AgentSpawner

from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.core.agents import spawner_core, spawner_sandbox_session
from bernstein.core.agents.agent_signals import AgentSignalManager, agent_signal_file
from bernstein.core.orchestration.multi_cell import MultiCellOrchestrator
from bernstein.core.orchestration.orchestrator import Orchestrator
from bernstein.core.sandbox import WorkspaceManifest
from bernstein.core.sandbox.backend import ExecResult, SandboxSession
from bernstein.core.sandbox.backends.docker import DockerSandboxSession
from bernstein.core.sandbox.selector import SandboxSelectionError
from bernstein.core.security.audit import AuditLog
from tests.unit.test_batch_agent_reap import _Server
from tests.unit.test_orchestrator import _build_orchestrator

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


class _FakeAdapter(CLIAdapter):
    """Minimal adapter that records direct-spawn calls."""

    def __init__(self, adapter_name: str = "claude") -> None:
        super().__init__()
        self._name = adapter_name
        self.spawn_calls: list[tuple[str, Path]] = []
        self.spawn_system_addenda: list[str] = []
        self.spawn_timeouts: list[int] = []

    def name(self) -> str:
        return self._name

    def spawn(
        self,
        *,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, object] | None = None,
        timeout_seconds: int = 1800,
        task_scope: str = "medium",
        budget_multiplier: float = 1.0,
        system_addendum: str = "",
    ) -> SpawnResult:
        del model_config, session_id, mcp_config
        del task_scope, budget_multiplier
        self.spawn_calls.append((prompt, workdir))
        self.spawn_system_addenda.append(system_addendum)
        self.spawn_timeouts.append(timeout_seconds)
        return SpawnResult(pid=99, log_path=workdir / ".sdd" / "logs" / "direct.log")

    def is_alive(self, pid: int) -> bool:  # pragma: no cover - not used
        return pid == 99

    def kill(self, pid: int) -> None:  # pragma: no cover - not used
        del pid


class _FakeSession(SandboxSession):
    """In-memory :class:`SandboxSession` for spawner-routing tests."""

    def __init__(self, *, backend_name: str, root: Path) -> None:
        self.backend_name = backend_name
        self.session_id = "fake-sess"
        self.workdir = str(root)
        self._root = root
        self._exec_calls: list[list[str]] = []
        self._exec_blocker: asyncio.Event | None = None
        self.exit_code = 0

    @property
    def exec_calls(self) -> list[list[str]]:
        return self._exec_calls

    async def read(self, path: str) -> bytes:
        return (self._root / path).read_bytes()

    async def write(self, path: str, data: bytes, *, mode: int = 0o644) -> None:
        del mode
        target = self._root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    async def exec(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        del cwd, env, timeout, stdin
        self._exec_calls.append(cmd.copy())
        if self._exec_blocker is not None:
            await self._exec_blocker.wait()
        return ExecResult(
            exit_code=self.exit_code,
            stdout=b"hello",
            stderr=b"",
            duration_seconds=0.01,
        )

    async def ls(self, path: str) -> list[str]:
        target = self._root / path
        return sorted(p.name for p in target.iterdir())

    async def snapshot(self) -> str:
        raise NotImplementedError

    async def shutdown(self) -> None:
        pass


def _build_spawner(tmp_path: Path, *, session: SandboxSession | None) -> tuple[AgentSpawner, _FakeAdapter]:
    adapter = _FakeAdapter("claude")
    with patch("bernstein.core.agents.spawner_core.get_registry", return_value=MagicMock()):
        spawner = AgentSpawner(
            adapter=adapter,
            templates_dir=tmp_path,
            workdir=tmp_path,
            use_worktrees=False,
            sandbox_session=session,
        )
    return spawner, adapter


def test_spawn_via_sandbox_session_routes_through_session(tmp_path: Path) -> None:
    """A non-worktree session causes exec/file ops to run via the session."""
    session_obj = _FakeSession(backend_name="docker", root=tmp_path)
    spawner, adapter = _build_spawner(tmp_path, session=session_obj)
    agent_session = AgentSession(id="S-7", role="backend")

    result = spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id="S-7",
        prompt="solve it",
        spawn_cwd=tmp_path,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=agent_session,
        adapter=adapter,
    )

    # Wait for the background thread's future to resolve.
    handle = spawner._sandbox_exec_handles["S-7"]  # pyright: ignore[reportPrivateUsage]
    handle.future.result(timeout=5.0)

    assert result.pid == 0
    assert agent_session.isolation == "container"
    assert agent_session.runtime_backend == "docker"
    assert adapter.spawn_calls == []
    # Prompt was written to the session-managed workdir.
    prompt_path = tmp_path / ".sdd" / "runtime" / "prompts" / "S-7.md"
    assert prompt_path.read_bytes() == b"solve it"
    # Adapter command was executed via session.exec at least once.
    assert session_obj.exec_calls, "session.exec was never invoked"


def test_sandbox_session_success_path_carries_system_addendum(tmp_path: Path) -> None:
    """Issue #3565: the session path that actually provisions must carry the addendum.

    This is the counterpart to the provisioning-failure test below. The
    success branch injects the prompt through the session's file primitive
    and execs a raw adapter command against it, never reaching
    ``adapter.spawn()``, so the completion/heartbeat instructions have to
    ride in the injected prompt itself.
    """
    session_obj = _FakeSession(backend_name="docker", root=tmp_path)
    spawner, adapter = _build_spawner(tmp_path, session=session_obj)
    agent_session = AgentSession(id="S-7a", role="backend")
    addendum = "## Heartbeat\n\nPOST /agents/<id>/heartbeat every 60s."

    spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id="S-7a",
        prompt="solve it",
        spawn_cwd=tmp_path,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=agent_session,
        adapter=adapter,
        system_addendum=addendum,
    )
    spawner._sandbox_exec_handles["S-7a"].future.result(timeout=5.0)  # pyright: ignore[reportPrivateUsage]

    assert adapter.spawn_calls == []
    written = (tmp_path / ".sdd" / "runtime" / "prompts" / "S-7a.md").read_text(encoding="utf-8")
    assert written.startswith("solve it")
    assert addendum in written


def test_worktree_session_does_not_trigger_routing(tmp_path: Path) -> None:
    """Worktree-backed sessions intentionally stay on the legacy path."""
    session_obj = _FakeSession(backend_name="worktree", root=tmp_path)
    spawner, _ = _build_spawner(tmp_path, session=session_obj)

    # Re-implement the dispatcher's gate inline so the test asserts the
    # exact predicate used in :meth:`AgentSpawner.spawn_for_tasks`.
    routes_through_session = (
        spawner.sandbox_session is not None
        and getattr(spawner.sandbox_session, "backend_name", "worktree") != "worktree"
    )
    assert routes_through_session is False
    # The session is still exposed for visibility, just not used for exec.
    assert spawner.sandbox_session is session_obj


def test_sandbox_session_check_alive_and_kill(tmp_path: Path) -> None:
    """Liveness and kill paths cooperate with the in-flight session future."""
    session_obj = _FakeSession(backend_name="docker", root=tmp_path)
    # Block exec until kill triggers cancellation, so the "still alive"
    # branch of _check_alive_sandbox_session is observable.
    block_loop = asyncio.new_event_loop()
    try:
        session_obj._exec_blocker = asyncio.Event()  # pyright: ignore[reportPrivateUsage]
    finally:
        block_loop.close()

    spawner, _ = _build_spawner(tmp_path, session=session_obj)
    agent_session = AgentSession(id="S-9", role="backend")

    spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id="S-9",
        prompt="busy",
        spawn_cwd=tmp_path,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=agent_session,
        adapter=_FakeAdapter("claude"),
    )

    # Liveness should report True while the future has not resolved.
    assert spawner._check_alive_sandbox_session(agent_session) is True  # pyright: ignore[reportPrivateUsage]

    # Kill cancels the future and clears the handle.
    spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
    assert "S-9" not in spawner._sandbox_exec_handles  # pyright: ignore[reportPrivateUsage]
    assert agent_session.status == "dead"


# ---------------------------------------------------------------------------
# Issue #2162: per-spawn sessions, sync-back, audit events, reachability
# ---------------------------------------------------------------------------


class _FakeBackend:
    """In-memory SandboxBackend that mints one :class:`_FakeSession` per create."""

    name = "docker"
    capabilities: frozenset[object] = frozenset()

    def __init__(self, root: Path, *, block_exec: bool = False, exec_exit_code: int = 0) -> None:
        self._root = root
        self._block_exec = block_exec
        self._exec_exit_code = exec_exit_code
        self.created: list[_FakeSession] = []
        self.destroyed: list[str] = []

    async def create(self, manifest: object, options: dict[str, object] | None = None) -> _FakeSession:
        del manifest, options
        session_obj = _FakeSession(backend_name="docker", root=self._root)
        session_obj.session_id = f"sbx-{len(self.created)}"
        session_obj.exit_code = self._exec_exit_code
        if self._block_exec:
            session_obj._exec_blocker = asyncio.Event()  # pyright: ignore[reportPrivateUsage]
        self.created.append(session_obj)
        return session_obj

    async def resume(self, snapshot_id: str) -> _FakeSession:
        raise NotImplementedError

    async def destroy(self, session: SandboxSession) -> None:
        self.destroyed.append(session.session_id)
        await session.shutdown()


def _build_spawner_with_backend(
    tmp_path: Path,
    *,
    backend: _FakeBackend,
    server_port: int | None = None,
    image: str = "img:test",
) -> tuple[AgentSpawner, _FakeAdapter]:
    adapter = _FakeAdapter("claude")
    with patch("bernstein.core.agents.spawner_core.get_registry", return_value=MagicMock()):
        spawner = AgentSpawner(
            adapter=adapter,
            templates_dir=tmp_path,
            workdir=tmp_path,
            use_worktrees=False,
            sandbox_backend=backend,  # pyright: ignore[reportArgumentType]
            sandbox_manifest_factory=lambda: WorkspaceManifest(root=str(tmp_path)),
            sandbox_options={"image": image},
            sandbox_server_port=server_port,
        )
    return spawner, adapter


def _wait_until(predicate: Callable[[], object], timeout: float = 5.0) -> None:
    """Poll *predicate* until truthy; exec-done callbacks run off-thread."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met within timeout")


def _spawn_one(spawner: AgentSpawner, adapter: _FakeAdapter, session_id: str) -> AgentSession:
    agent_session = AgentSession(id=session_id, role="backend")
    spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id=session_id,
        prompt="do the thing",
        spawn_cwd=spawner._workdir,  # pyright: ignore[reportPrivateUsage]
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=agent_session,
        adapter=adapter,
    )
    return agent_session


def test_backend_wiring_activates_session_routing(tmp_path: Path) -> None:
    """Backend + manifest factory activates the routing gate without a session."""
    backend = _FakeBackend(tmp_path)
    spawner, _ = _build_spawner_with_backend(tmp_path, backend=backend)
    assert spawner.sandbox_session is None
    assert spawner._sandbox_session_routing_active() is True  # pyright: ignore[reportPrivateUsage]


def test_per_spawn_session_provisioned_and_destroyed(tmp_path: Path) -> None:
    """Each spawn gets its own session; it is destroyed when the future resolves."""
    backend = _FakeBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)

    agent_session = _spawn_one(spawner, adapter, "S-20")
    handle = spawner._sandbox_exec_handles["S-20"]  # pyright: ignore[reportPrivateUsage]
    handle.future.result(timeout=5.0)

    _wait_until(lambda: backend.destroyed)
    assert len(backend.created) == 1
    assert backend.destroyed == [backend.created[0].session_id]
    assert "S-20" not in spawner._sandbox_owned_sessions  # pyright: ignore[reportPrivateUsage]
    assert agent_session.runtime_backend == "docker"


def test_per_spawn_sessions_are_distinct_across_spawns(tmp_path: Path) -> None:
    """Two spawns never share a session (one container per agent)."""
    backend = _FakeBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)

    _spawn_one(spawner, adapter, "S-21")
    _spawn_one(spawner, adapter, "S-22")
    for session_id in ("S-21", "S-22"):
        spawner._sandbox_exec_handles[session_id].future.result(timeout=5.0)  # pyright: ignore[reportPrivateUsage]

    _wait_until(lambda: len(backend.destroyed) == 2)
    assert len(backend.created) == 2
    assert backend.created[0].session_id != backend.created[1].session_id


def test_kill_destroys_per_spawn_session(tmp_path: Path) -> None:
    """kill() cancels the exec and tears down the agent's own session."""
    backend = _FakeBackend(tmp_path, block_exec=True)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)

    agent_session = _spawn_one(spawner, adapter, "S-23")
    assert spawner._check_alive_sandbox_session(agent_session) is True  # pyright: ignore[reportPrivateUsage]

    spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
    _wait_until(lambda: backend.destroyed)
    assert "S-23" not in spawner._sandbox_owned_sessions  # pyright: ignore[reportPrivateUsage]
    assert agent_session.status == "dead"


def test_sync_back_invoked_on_completion(tmp_path: Path) -> None:
    """The exec-done callback bundles the sandbox clone (best effort)."""
    backend = _FakeBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)

    _spawn_one(spawner, adapter, "S-24")
    spawner._sandbox_exec_handles["S-24"].future.result(timeout=5.0)  # pyright: ignore[reportPrivateUsage]

    session_obj = backend.created[0]
    _wait_until(lambda: any(call[:3] == ["git", "bundle", "create"] for call in session_obj.exec_calls))
    bundle_calls = [call for call in session_obj.exec_calls if call[:3] == ["git", "bundle", "create"]]
    assert bundle_calls[0][3] == "/tmp/S-24.bundle"


def test_provisioning_failure_falls_back_to_direct_spawn(tmp_path: Path) -> None:
    """A backend that cannot create sessions falls back to adapter.spawn."""

    class _BrokenBackend(_FakeBackend):
        async def create(self, manifest: object, options: dict[str, object] | None = None) -> _FakeSession:
            raise RuntimeError("daemon went away")

    backend = _BrokenBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)

    agent_session = AgentSession(id="S-25", role="backend", timeout_s=5400)
    result = spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id="S-25",
        prompt="fallback",
        spawn_cwd=tmp_path,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=agent_session,
        adapter=adapter,
    )
    assert result.pid == 99
    assert adapter.spawn_calls == [("fallback", tmp_path)]
    assert adapter.spawn_timeouts == [5400]
    assert "S-25" not in spawner._sandbox_owned_sessions  # pyright: ignore[reportPrivateUsage]


def test_provisioning_failure_fallback_forwards_system_addendum(tmp_path: Path) -> None:
    """Issue #3565: the session-provisioning-failure fallback to a direct
    adapter spawn must still carry ``system_addendum`` through, or an
    agent that lands on this degrade path never gets its
    completion/heartbeat instructions."""

    class _BrokenBackend(_FakeBackend):
        async def create(self, manifest: object, options: dict[str, object] | None = None) -> _FakeSession:
            raise RuntimeError("daemon went away")

    backend = _BrokenBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)

    agent_session = AgentSession(id="S-25b", role="backend")
    spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id="S-25b",
        prompt="fallback",
        spawn_cwd=tmp_path,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=agent_session,
        adapter=adapter,
        system_addendum="## Response style: terse\n\nheartbeat instructions",
    )
    assert adapter.spawn_system_addenda == ["## Response style: terse\n\nheartbeat instructions"]


# ---------------------------------------------------------------------------
# Issue #2809: explicit --sandbox docker must never silently degrade to host.
#
# The first loud-fail (explicit_attach.attach_docker_backend) only covers a
# missing SDK / dead daemon: ensure_available() pings the daemon but does not
# check image existence, so a LIVE daemon with a MISSING image passes wiring
# and fails later at containers.run with ImageNotFound. That per-spawn
# provisioning failure used to warn + fall back to a host spawn, dropping the
# isolation boundary the operator explicitly asked for. For an explicit
# override it must surface as SandboxSelectionError instead.
# ---------------------------------------------------------------------------


class _FakeImageNotFound(Exception):
    """Stand-in for ``docker.errors.ImageNotFound`` (no SDK needed in tests)."""


class _ImageMissingBackend(_FakeBackend):
    """Live-daemon backend whose containers.run cannot find the agent image.

    ``ensure_available`` (SDK import + daemon ping) would have succeeded for
    this backend; the failure only manifests at ``create`` time, exactly the
    #2809 second-fallback condition.
    """

    async def create(self, manifest: object, options: dict[str, object] | None = None) -> _FakeSession:
        del manifest, options
        raise _FakeImageNotFound("404 Client Error: No such image: bernstein-agent:latest")


def test_explicit_docker_missing_image_raises_and_never_runs_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit --sandbox docker + live daemon + missing image fails loudly."""
    monkeypatch.setenv("BERNSTEIN_SANDBOX_RUNTIME", "docker")
    backend = _ImageMissingBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend, image="bernstein-agent:latest")

    agent_session = AgentSession(id="S-2809", role="backend")
    with pytest.raises(SandboxSelectionError) as excinfo:
        spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
            session_id="S-2809",
            prompt="isolate me",
            spawn_cwd=tmp_path,
            model_config=ModelConfig("sonnet", "high"),
            mcp_config=None,
            session=agent_session,
            adapter=adapter,
        )

    # The message names the cause so the operator can act.
    message = str(excinfo.value)
    assert "bernstein-agent:latest" in message
    assert "docker" in message.lower()
    # Isolation was NOT downgraded to a host spawn.
    assert adapter.spawn_calls == []
    assert agent_session.isolation != IsolationMode.WORKTREE.value
    assert agent_session.isolation != IsolationMode.CONTAINER.value
    assert "S-2809" not in spawner._sandbox_owned_sessions  # pyright: ignore[reportPrivateUsage]


def test_auto_selected_docker_missing_image_falls_back_quietly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Auto-selected sandbox (no explicit --sandbox flag) still degrades gracefully."""
    monkeypatch.delenv("BERNSTEIN_SANDBOX_RUNTIME", raising=False)
    backend = _ImageMissingBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend, image="bernstein-agent:latest")

    agent_session = AgentSession(id="S-auto", role="backend")
    result = spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id="S-auto",
        prompt="isolate me",
        spawn_cwd=tmp_path,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=agent_session,
        adapter=adapter,
    )

    # No raise: fell back to the direct adapter spawn on the host.
    assert result.pid == 99
    assert adapter.spawn_calls == [("isolate me", tmp_path)]
    assert "S-auto" not in spawner._sandbox_owned_sessions  # pyright: ignore[reportPrivateUsage]


def test_reachability_probe_warns_when_unreachable(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A failed in-container TCP probe logs a warning and never fails the spawn."""
    backend = _FakeBackend(tmp_path, exec_exit_code=1)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend, server_port=8052)

    with caplog.at_level(logging.WARNING, logger="bernstein.core.agents.spawner_core"):
        _spawn_one(spawner, adapter, "S-26")
        spawner._sandbox_exec_handles["S-26"].future.result(timeout=5.0)  # pyright: ignore[reportPrivateUsage]

    assert any("cannot reach the task server" in record.getMessage() for record in caplog.records)
    # The probe itself was routed through the session.
    probe_calls = [call for call in backend.created[0].exec_calls if call[0] == "python3"]
    assert probe_calls and "socket.create_connection" in probe_calls[0][2]


def test_audit_events_appended_for_session_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lifecycle events land in the HMAC-chained audit log."""
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    backend = _FakeBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)

    _spawn_one(spawner, adapter, "S-27")
    spawner._sandbox_exec_handles["S-27"].future.result(timeout=5.0)  # pyright: ignore[reportPrivateUsage]

    audit_dir = tmp_path / ".sdd" / "audit"

    def _event_types() -> list[str]:
        events: list[str] = []
        for jsonl in audit_dir.glob("*.jsonl"):
            for line in jsonl.read_text(encoding="utf-8").splitlines():
                events.append(json.loads(line)["event_type"])
        return events

    _wait_until(lambda: "sandbox.session_destroy" in _event_types())
    types = _event_types()
    for expected in (
        "sandbox.session_create",
        "sandbox.exec_start",
        "sandbox.exec_end",
        "sandbox.session_destroy",
    ):
        assert expected in types, f"missing audit event {expected} in {types}"

    valid, errors = AuditLog(audit_dir=audit_dir).verify()
    assert valid, f"audit chain not verifiable: {errors}"


@pytest.mark.parametrize("evidence", [None, {"resource_id": "immutable-id", "created_at": "original"}, {}])
def test_session_create_audit_names_the_owning_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: dict[str, str] | None
) -> None:
    """The create record carries the spawn's task ids, so a session that is never
    destroyed can be traced to the task it was provisioned for (#5112)."""
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    backend = _FakeBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)
    original_create = backend.create
    original_log = AuditLog.log
    recorded_events = []

    def record_event(*args, **kwargs):
        event = original_log(*args, **kwargs)
        recorded_events.append(event)
        return event

    monkeypatch.setattr(AuditLog, "log", record_event)

    async def create_with_evidence(*args, **kwargs):
        created = await original_create(*args, **kwargs)
        if evidence is not None:
            created.removal_evidence = evidence
        return created

    monkeypatch.setattr(backend, "create", create_with_evidence)

    agent_session = AgentSession(id="S-31", role="backend", task_ids=["T-a", "T-b"])
    spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id="S-31",
        prompt="do the thing",
        spawn_cwd=tmp_path,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=agent_session,
        adapter=adapter,
    )
    spawner._sandbox_exec_handles["S-31"].future.result(timeout=5.0)  # pyright: ignore[reportPrivateUsage]

    creates = AuditLog(audit_dir=tmp_path / ".sdd" / "audit").query(event_type="sandbox.session_create")
    assert len(creates) == 1
    assert creates[0].details["agent_session_id"] == "S-31"
    assert creates[0].details["task_ids"] == ["T-a", "T-b"]
    recorded_create = next(event for event in recorded_events if event.event_type == "sandbox.session_create")
    if evidence is None:
        assert "removal_evidence" not in recorded_create.details
    else:
        assert recorded_create.details["removal_evidence"] == evidence
        evidence["later"] = "mutation"
        assert "later" not in recorded_create.details["removal_evidence"]


@pytest.mark.parametrize(
    "evidence",
    ["abc", ["x"], 5, {"resource_id": object()}, {5: "resource-id"}, [["resource_id", "id"]]],
    ids=["string", "list", "int", "non-serializable-value", "non-string-key", "list-of-pairs"],
)
def test_invalid_removal_evidence_preserves_sandbox_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, evidence: object
) -> None:
    """Invalid optional evidence cannot hide a sandbox or trigger host fallback."""
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    backend = _FakeBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)
    original_create = backend.create

    async def create_with_evidence(*args, **kwargs):
        created = await original_create(*args, **kwargs)
        monkeypatch.setattr(created, "removal_evidence", evidence)
        return created

    monkeypatch.setattr(backend, "create", create_with_evidence)
    with caplog.at_level(logging.WARNING):
        session = _spawn_one(spawner, adapter, "S-bad-evidence")

    assert adapter.spawn_calls == []
    assert len(backend.created) == 1
    assert session.isolation == "container"
    spawner._sandbox_exec_handles[session.id].future.result(timeout=5.0)  # pyright: ignore[reportPrivateUsage]
    _wait_until(lambda: backend.destroyed)
    assert backend.destroyed == [backend.created[0].session_id]
    assert "Invalid sandbox removal evidence" in caplog.text

    audit = AuditLog(audit_dir=tmp_path / ".sdd" / "audit")
    creates = audit.query(event_type="sandbox.session_create")
    assert len(creates) == 1
    assert creates[0].resource_id == backend.created[0].session_id
    assert creates[0].details["agent_session_id"] == session.id
    assert "removal_evidence" not in creates[0].details
    _wait_until(lambda: len(audit.query(event_type="sandbox.session_destroy")) == 1)
    assert audit.verify() == (True, [])


def test_concurrent_lifecycles_keep_audit_chain_verifiable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent emissions from spawn + exec-done threads never fork the HMAC chain.

    Overlapping spawns emit session_create/exec_start from the spawning
    threads while exec_end/session_destroy fire from per-agent exec-done
    callback threads. Unserialized appends would recover the same chain
    tail twice and write sibling records, so verify() - not mere event
    presence - is the assertion that matters here.
    """
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    backend = _FakeBackend(tmp_path)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)

    session_ids = [f"S-CC-{i}" for i in range(4)]
    spawn_threads = [threading.Thread(target=_spawn_one, args=(spawner, adapter, sid)) for sid in session_ids]
    for thread in spawn_threads:
        thread.start()
    for thread in spawn_threads:
        thread.join(timeout=10.0)

    for sid in session_ids:
        spawner._sandbox_exec_handles[sid].future.result(timeout=5.0)  # pyright: ignore[reportPrivateUsage]

    audit_dir = tmp_path / ".sdd" / "audit"

    def _destroy_events() -> int:
        count = 0
        for jsonl in audit_dir.glob("*.jsonl"):
            for line in jsonl.read_text(encoding="utf-8").splitlines():
                if json.loads(line)["event_type"] == "sandbox.session_destroy":
                    count += 1
        return count

    _wait_until(lambda: _destroy_events() >= len(session_ids))

    valid, errors = AuditLog(audit_dir=audit_dir).verify()
    assert valid, f"audit chain forked under concurrent emission: {errors}"
    assert errors == []


class _GitBundleSession(_FakeSession):
    """Fake session whose exec runs real git against a local clone.

    The sandbox-absolute ``/tmp/<sid>.bundle`` path is redirected into a
    per-test directory so the sync-back flow never touches the real /tmp.
    """

    def __init__(self, *, clone_root: Path, bundle_dir: Path) -> None:
        super().__init__(backend_name="docker", root=clone_root)
        self._clone_root = clone_root
        self._bundle_dir = bundle_dir

    async def exec(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        del cwd, env, timeout, stdin
        argv = [str(self._bundle_dir / Path(arg).name) if arg.startswith("/tmp/") else arg for arg in cmd]
        proc = subprocess.run(argv, cwd=self._clone_root, capture_output=True, check=False)
        return ExecResult(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr, duration_seconds=0.0)

    async def read(self, path: str) -> bytes:
        return (self._bundle_dir / Path(path).name).read_bytes()


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_sync_back_fetches_bundle_refs_into_host_repo(tmp_path: Path) -> None:
    """Committed sandbox work becomes refs/remotes/sandbox/<sid>/* on the host."""
    host = tmp_path / "host"
    host.mkdir()
    _git(["init", "-q", "-b", "main"], host)
    (host / "a.txt").write_text("one")
    _git(["add", "."], host)
    _git(["commit", "-q", "-m", "init"], host)

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(host), str(clone)], check=True, capture_output=True)
    _git(["checkout", "-q", "-b", "agent-work"], clone)
    (clone / "b.txt").write_text("two")
    _git(["add", "."], clone)
    _git(["commit", "-q", "-m", "agent commit"], clone)

    bundle_dir = tmp_path / "bundles"
    bundle_dir.mkdir()
    session_obj = _GitBundleSession(clone_root=clone, bundle_dir=bundle_dir)
    spawner, _ = _build_spawner(host, session=None)

    spawner._sync_back_sandbox_work(session_obj, "S-42")  # pyright: ignore[reportPrivateUsage]

    assert (host / ".sdd" / "runtime" / "sandbox" / "S-42.bundle").exists()
    refs = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname)", "refs/remotes/sandbox/S-42/"],
        cwd=host,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "refs/remotes/sandbox/S-42/agent-work" in refs


# ---------------------------------------------------------------------------
# Signal files reach an agent whose sandbox does not mount the run's checkout
# ---------------------------------------------------------------------------


def _relay_running(session_id: str) -> bool:
    return any(thread.name == f"signal-relay-{session_id}" for thread in threading.enumerate())


@pytest.fixture
def signal_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AgentSpawner, _FakeAdapter, Path, Path]:
    """A spawner whose agents keep running in a root apart from the run's checkout."""
    monkeypatch.setattr(spawner_sandbox_session, "_SIGNAL_RELAY_INTERVAL_S", 0.02, raising=False)
    checkout = tmp_path / "checkout"
    sandbox = tmp_path / "sandbox"
    checkout.mkdir()
    sandbox.mkdir()
    spawner, adapter = _build_spawner_with_backend(checkout, backend=_FakeBackend(sandbox, block_exec=True))
    return spawner, adapter, checkout, sandbox


def test_signals_reach_the_path_the_sandbox_agent_reads(
    signal_sandbox: tuple[AgentSpawner, _FakeAdapter, Path, Path],
) -> None:
    """Both signals arrive where the instructions point; other agents' files do not."""
    spawner, adapter, checkout, sandbox = signal_sandbox
    agent_session = _spawn_one(spawner, adapter, "S-60")
    signals = AgentSignalManager(checkout)
    try:
        signals.write_shutdown("S-other", reason="stalled", task_title="Task")
        signals.write_wakeup("S-60", task_title="Task", elapsed_s=60, last_activity_ago_s=30)
        signals.write_shutdown("S-60", reason="stalled", task_title="Task")

        for name in ("WAKEUP", "SHUTDOWN"):
            source = checkout / ".sdd" / "runtime" / "signals" / "S-60" / name
            target = sandbox / agent_signal_file("S-60", name)
            _wait_until(lambda t=target, s=source: t.is_file() and t.read_bytes() == s.read_bytes())
        assert [path.name for path in (sandbox / ".sdd" / "runtime" / "signals").iterdir()] == ["S-60"]
    finally:
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]


def test_withdrawn_signal_reads_as_empty_in_the_sandbox(
    signal_sandbox: tuple[AgentSpawner, _FakeAdapter, Path, Path],
) -> None:
    """A cancelled drain removes SHUTDOWN; the agent must not act on the old copy."""
    spawner, adapter, checkout, sandbox = signal_sandbox
    agent_session = _spawn_one(spawner, adapter, "S-61")
    target = sandbox / agent_signal_file("S-61", "SHUTDOWN")
    try:
        AgentSignalManager(checkout).write_shutdown("S-61", reason="drain", task_title="Task")
        _wait_until(lambda: target.is_file() and target.read_bytes())

        (checkout / ".sdd" / "runtime" / "signals" / "S-61" / "SHUTDOWN").unlink()
        _wait_until(lambda: target.read_bytes() == b"")
    finally:
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]


def test_failed_signal_write_is_retried(
    signal_sandbox: tuple[AgentSpawner, _FakeAdapter, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One backend error does not lose the signal."""
    spawner, adapter, checkout, sandbox = signal_sandbox
    agent_session = _spawn_one(spawner, adapter, "S-62")
    write = _FakeSession.write
    attempts: list[str] = []

    async def _fail_once(self: _FakeSession, path: str, data: bytes, *, mode: int = 0o644) -> None:
        attempts.append(path)
        if len(attempts) == 1:
            raise OSError("daemon busy")
        await write(self, path, data, mode=mode)

    monkeypatch.setattr(_FakeSession, "write", _fail_once)
    target = sandbox / agent_signal_file("S-62", "SHUTDOWN")
    try:
        AgentSignalManager(checkout).write_shutdown("S-62", reason="stalled", task_title="Task")
        _wait_until(lambda: target.is_file() and target.read_bytes())
        assert len(attempts) >= 2
    finally:
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]


def test_signal_relay_ends_with_the_agent(
    signal_sandbox: tuple[AgentSpawner, _FakeAdapter, Path, Path],
) -> None:
    """Nothing is written to a sandbox after its agent is gone."""
    spawner, adapter, checkout, sandbox = signal_sandbox
    agent_session = _spawn_one(spawner, adapter, "S-63")
    try:
        assert _relay_running("S-63")
    finally:
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
    _wait_until(lambda: not _relay_running("S-63"))

    AgentSignalManager(checkout).write_shutdown("S-63", reason="late", task_title="Task")
    assert not (sandbox / agent_signal_file("S-63", "SHUTDOWN")).exists()


def test_signal_relay_refuses_a_directory_outside_the_signal_root(
    signal_sandbox: tuple[AgentSpawner, _FakeAdapter, Path, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A symlinked signal directory must not carry other host files into a sandbox."""
    spawner, adapter, checkout, sandbox = signal_sandbox
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SHUTDOWN").write_text("host data", encoding="utf-8")
    signals_root = checkout / ".sdd" / "runtime" / "signals"
    signals_root.mkdir(parents=True)
    (signals_root / "S-64").symlink_to(outside, target_is_directory=True)

    with caplog.at_level(logging.WARNING):
        agent_session = _spawn_one(spawner, adapter, "S-64")
        try:
            _wait_until(lambda: "Not relaying signals to sandbox agent S-64" in caplog.text)
            _wait_until(lambda: not _relay_running("S-64"))
            assert not (sandbox / ".sdd" / "runtime" / "signals").exists()
        finally:
            spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]


# ---------------------------------------------------------------------------
# A kill keeps what the agent had already committed
# ---------------------------------------------------------------------------


class _RunningAgentSession(_GitBundleSession):
    """The agent command runs until told to exit; git commands run for real."""

    def __init__(self, *, clone_root: Path, bundle_dir: Path) -> None:
        super().__init__(clone_root=clone_root, bundle_dir=bundle_dir)
        self.bundle_calls = 0
        self.hang: threading.Event | None = None
        self.agent_exits = threading.Event()

    async def exec(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        if cmd[0] != "git":
            while not self.agent_exits.is_set():
                await asyncio.sleep(0.005)
            return ExecResult(exit_code=0, stdout=b"", stderr=b"", duration_seconds=0.0)
        if cmd[:2] == ["git", "bundle"]:
            self.bundle_calls += 1
            if self.hang is not None:
                self.hang.wait(10.0)
        return await super().exec(cmd, cwd=cwd, env=env, timeout=timeout, stdin=stdin)


def _spawn_in_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str
) -> tuple[AgentSpawner, AgentSession, _FakeBackend, _RunningAgentSession, Path]:
    """Start an agent in a clone of a host repository."""
    host, clone, bundles = tmp_path / "host", tmp_path / "clone", tmp_path / "bundles"
    host.mkdir()
    bundles.mkdir()
    _git(["init", "-q", "-b", "main"], host)
    _git(["commit", "-q", "--allow-empty", "-m", "init"], host)
    _git(["clone", "-q", str(host), str(clone)], tmp_path)
    session_obj = _RunningAgentSession(clone_root=clone, bundle_dir=bundles)
    backend = _FakeBackend(clone)

    async def _create(manifest: object, options: dict[str, object] | None = None) -> _FakeSession:
        del manifest, options
        return session_obj

    monkeypatch.setattr(backend, "create", _create)
    spawner, adapter = _build_spawner_with_backend(host, backend=backend)
    return spawner, _spawn_one(spawner, adapter, session_id), backend, session_obj, host


def _synced_subjects(host: Path, session_id: str) -> str:
    return subprocess.run(
        ["git", "log", "--format=%s", f"--remotes=sandbox/{session_id}"],
        cwd=host,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_kill_retrieves_commits_before_destroying_the_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A commit made after SHUTDOWN survives an agent that did not exit in time."""
    spawner, agent_session, backend, session_obj, host = _spawn_in_clone(tmp_path, monkeypatch, "S-70")
    handle = spawner._sandbox_exec_handles["S-70"]  # pyright: ignore[reportPrivateUsage]
    _git(["commit", "-q", "--allow-empty", "-m", "[WIP] saved work"], tmp_path / "clone")

    spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]

    assert _synced_subjects(host, "S-70").splitlines()[0] == "[WIP] saved work"
    _wait_until(handle.future.done)
    assert handle.future.cancelled()
    assert session_obj.bundle_calls == 1
    assert backend.destroyed == [session_obj.session_id]
    assert agent_session.status == "dead"


def test_kill_does_not_wait_for_a_sandbox_that_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The kill goes ahead at the limit even if the backend ignores its timeout."""
    monkeypatch.setattr(spawner_core, "_KILL_SYNC_BACK_LIMIT_S", 1, raising=False)
    spawner, agent_session, backend, session_obj, _ = _spawn_in_clone(tmp_path, monkeypatch, "S-71")
    session_obj.hang = threading.Event()
    try:
        with caplog.at_level(logging.WARNING):
            started = time.monotonic()
            spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
            elapsed = time.monotonic() - started
        assert elapsed < 5.0
        assert "did not finish within 1 s" in caplog.text
        assert backend.destroyed == [session_obj.session_id]
        assert agent_session.status == "dead"
    finally:
        session_obj.hang.set()


def test_kill_without_new_commits_leaves_no_refs_and_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The usual kill has nothing to save and says nothing about it."""
    spawner, agent_session, backend, session_obj, host = _spawn_in_clone(tmp_path, monkeypatch, "S-72")
    with caplog.at_level(logging.WARNING):
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
    assert session_obj.bundle_calls == 1
    assert _synced_subjects(host, "S-72") == ""
    assert "sync-back" not in caplog.text
    assert backend.destroyed == [session_obj.session_id]


def test_kill_leaves_a_running_sync_back_its_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An agent that exited and is then killed keeps its container until its commits are out."""
    spawner, agent_session, backend, session_obj, host = _spawn_in_clone(tmp_path, monkeypatch, "S-73")
    _git(["commit", "-q", "--allow-empty", "-m", "finished work"], tmp_path / "clone")
    session_obj.hang = threading.Event()
    try:
        session_obj.agent_exits.set()
        _wait_until(lambda: session_obj.bundle_calls)

        started = time.monotonic()
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
        assert time.monotonic() - started < 2.0
        assert agent_session.status == "dead"
        assert backend.destroyed == []
    finally:
        session_obj.hang.set()

    _wait_until(lambda: backend.destroyed)
    assert _synced_subjects(host, "S-73").splitlines()[0] == "finished work"
    assert session_obj.bundle_calls == 1
    assert backend.destroyed == [session_obj.session_id]


def test_sandbox_is_destroyed_when_the_sync_back_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exec-done callback cleans up after its own failure, killed or not."""
    spawner, agent_session, backend, session_obj, _ = _spawn_in_clone(tmp_path, monkeypatch, "S-74")
    syncing, release = threading.Event(), threading.Event()

    def _broken_sync(*_args: object, **_kwargs: object) -> None:
        syncing.set()
        release.wait(10.0)
        raise RuntimeError("sync-back broke")

    monkeypatch.setattr(spawner, "_sync_back_sandbox_work", _broken_sync)
    try:
        session_obj.agent_exits.set()
        assert syncing.wait(5.0)
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
        assert backend.destroyed == []
    finally:
        release.set()
    _wait_until(lambda: backend.destroyed)
    assert backend.destroyed == [session_obj.session_id]


def test_kill_after_the_exit_was_handled_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The usual reap of a finished agent neither syncs nor destroys again."""
    spawner, agent_session, backend, session_obj, _ = _spawn_in_clone(tmp_path, monkeypatch, "S-75")
    session_obj.agent_exits.set()
    _wait_until(lambda: backend.destroyed)

    spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]

    assert session_obj.bundle_calls == 1
    assert backend.destroyed == [session_obj.session_id]
    assert agent_session.status == "dead"


def test_kill_destroys_the_sandbox_when_the_cancel_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error while cancelling must not leave the container behind."""
    spawner, agent_session, backend, session_obj, _ = _spawn_in_clone(tmp_path, monkeypatch, "S-76")
    handle = spawner._sandbox_exec_handles["S-76"]  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(spawner_core, "cancel_session_exec", MagicMock(side_effect=ValueError("cancel broke")))
    try:
        with pytest.raises(ValueError, match="cancel broke"):
            spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
        assert backend.destroyed == [session_obj.session_id]
    finally:
        session_obj.agent_exits.set()
    _wait_until(handle.future.done)
    assert backend.destroyed == [session_obj.session_id]


def test_completed_agent_that_does_not_exit_is_stopped_after_its_commits_are_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing watches a completed agent, so its sandbox does not outlive the reap."""
    monkeypatch.setattr(spawner_core, "_COMPLETION_EXIT_GRACE_S", 0.2, raising=False)
    spawner, agent_session, backend, session_obj, host = _spawn_in_clone(tmp_path, monkeypatch, "S-78")
    handle = spawner._sandbox_exec_handles["S-78"]  # pyright: ignore[reportPrivateUsage]
    _git(["commit", "-q", "--allow-empty", "-m", "completed work"], tmp_path / "clone")
    try:
        spawner.reap_completed_agent(agent_session, skip_merge=True)

        assert backend.destroyed == [session_obj.session_id]
        assert _synced_subjects(host, "S-78").splitlines()[0] == "completed work"
        _wait_until(handle.future.done)
        assert handle.future.cancelled()
        assert session_obj.bundle_calls == 1
    finally:
        session_obj.agent_exits.set()


def test_completed_agent_that_exits_in_time_is_not_cut_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An agent still finishing keeps its own exit, fetch and log."""
    spawner, agent_session, backend, session_obj, host = _spawn_in_clone(tmp_path, monkeypatch, "S-79")
    handle = spawner._sandbox_exec_handles["S-79"]  # pyright: ignore[reportPrivateUsage]
    _git(["commit", "-q", "--allow-empty", "-m", "completed work"], tmp_path / "clone")
    timer = threading.Timer(0.3, session_obj.agent_exits.set)
    timer.start()
    try:
        spawner.reap_completed_agent(agent_session, skip_merge=True)

        assert handle.future.done()
        assert not handle.future.cancelled()
        _wait_until(lambda: backend.destroyed)
        assert _synced_subjects(host, "S-79").splitlines()[0] == "completed work"
        assert backend.destroyed == [session_obj.session_id]
    finally:
        timer.cancel()
        session_obj.agent_exits.set()


def test_two_task_sandbox_agent_is_stopped_only_after_the_second_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(spawner_core, "_COMPLETION_EXIT_GRACE_S", 0.2, raising=False)
    spawner, agent_session, backend, session_obj, host = _spawn_in_clone(tmp_path, monkeypatch, "S-80")
    handle = spawner._sandbox_exec_handles["S-80"]  # pyright: ignore[reportPrivateUsage]
    server = _Server(T_1="done", T_2="claimed")
    orch = _build_orchestrator(tmp_path / "orch", httpx.MockTransport(server.handler))
    orch._spawner = spawner
    agent_session.task_ids = ["T-1", "T-2"]
    orch._agents[agent_session.id] = agent_session
    for task_id in agent_session.task_ids:
        orch._task_to_session[task_id] = agent_session.id

    _git(["commit", "-q", "--allow-empty", "-m", "first task"], tmp_path / "clone")
    try:
        for _ in range(12):
            orch.tick()
        assert not handle.future.done()
        assert backend.destroyed == []
        assert server.gave_away("T-2") == []

        _git(["commit", "-q", "--allow-empty", "-m", "second task"], tmp_path / "clone")
        server.statuses["T-2"] = "done"
        orch.tick()

        assert backend.destroyed == [session_obj.session_id]
        assert _synced_subjects(host, "S-80").splitlines()[0] == "second task"
        _wait_until(handle.future.done)
    finally:
        session_obj.agent_exits.set()


def test_cancel_tolerates_an_exec_that_just_ended(tmp_path: Path) -> None:
    """The exec's loop can close between the check and the cancel."""
    loop = asyncio.new_event_loop()
    loop.close()
    handle = spawner_sandbox_session.SandboxExecHandle(
        session_id="S-77",
        backend_name="docker",
        future=Future(),
        log_path=tmp_path / "log",
        loop=loop,
        task=MagicMock(),
    )
    spawner_sandbox_session.cancel_session_exec(handle)


# ---------------------------------------------------------------------------
# An exec timeout keeps what the agent had already committed
# ---------------------------------------------------------------------------


class _FakeContainer:
    """Stand-in for a docker container: killed by the daemon, restartable.

    Git commands run for real in a local clone. Any other command blocks
    until the container is killed, like an agent that overruns its limit.
    """

    def __init__(self, *, clone_root: Path, bundle_dir: Path) -> None:
        self._clone_root = clone_root
        self._bundle_dir = bundle_dir
        self.running = True
        self.removed = False
        self.start_error: Exception | None = None
        self.calls: list[str] = []
        self._killed = threading.Event()

    def exec_run(self, cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if not self.running:
            raise RuntimeError("container is not running")
        if cmd[0] == "mkdir":
            return SimpleNamespace(exit_code=0, output=b"")
        if cmd[0] != "git":
            self._killed.wait(10.0)
            return SimpleNamespace(exit_code=137, output=(b"", b""))
        argv = [str(self._bundle_dir / Path(arg).name) if arg.startswith("/tmp/") else arg for arg in cmd]
        proc = subprocess.run(argv, cwd=self._clone_root, capture_output=True, check=False)
        return SimpleNamespace(exit_code=proc.returncode, output=(proc.stdout, proc.stderr))

    def put_archive(self, path: str, data: bytes) -> bool:
        del path, data
        return True

    def get_archive(self, path: str) -> tuple[list[bytes], None]:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            tf.add(self._bundle_dir / Path(path).name, arcname=Path(path).name)
        return [buf.getvalue()], None

    def kill(self) -> None:
        self.calls.append("kill")
        self.running = False
        self._killed.set()

    def start(self) -> None:
        self.calls.append("start")
        if self.start_error is not None:
            raise self.start_error
        self.running = True

    def stop(self, timeout: int = 0) -> None:
        del timeout
        self.running = False

    def remove(self, force: bool = False) -> None:
        del force
        self.calls.append("remove")
        self.running = False
        self.removed = True


def _spawn_in_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str
) -> tuple[AgentSpawner, AgentSession, _FakeContainer, Path]:
    """Start an agent that has one commit and a one second exec limit."""
    host, clone, bundles = tmp_path / "host", tmp_path / "clone", tmp_path / "bundles"
    host.mkdir()
    bundles.mkdir()
    _git(["init", "-q", "-b", "main"], host)
    _git(["commit", "-q", "--allow-empty", "-m", "init"], host)
    _git(["clone", "-q", str(host), str(clone)], tmp_path)
    _git(["commit", "-q", "--allow-empty", "-m", "work before the limit"], clone)
    container = _FakeContainer(clone_root=clone, bundle_dir=bundles)
    session_obj = DockerSandboxSession(
        session_id="sbx-timeout", container=container, workdir="/workspace", base_env={}, default_timeout=1
    )
    backend = _FakeBackend(clone)

    async def _create(manifest: object, options: dict[str, object] | None = None) -> DockerSandboxSession:
        del manifest, options
        return session_obj

    monkeypatch.setattr(backend, "create", _create)
    spawner, adapter = _build_spawner_with_backend(host, backend=backend)
    manifest = WorkspaceManifest(root=str(clone), timeout_seconds=1)
    monkeypatch.setattr(spawner, "_sandbox_manifest_factory", lambda: manifest)
    return spawner, _spawn_one(spawner, adapter, session_id), container, host


def test_exec_timeout_retrieves_commits_before_destroying_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The container an exec timeout killed is restarted for the fetch."""
    spawner, _, container, host = _spawn_in_container(tmp_path, monkeypatch, "S-80")
    handle = spawner._sandbox_exec_handles["S-80"]  # pyright: ignore[reportPrivateUsage]

    _wait_until(lambda: container.removed, timeout=10.0)

    assert isinstance(handle.future.exception(), TimeoutError)
    assert _synced_subjects(host, "S-80").splitlines()[0] == "work before the limit"
    assert container.calls == ["kill", "start", "remove"]
    assert not container.running


def test_sandbox_is_destroyed_when_the_restart_after_a_timeout_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A daemon that cannot restart the container still gets it removed."""
    with caplog.at_level(logging.WARNING):
        spawner, _, container, host = _spawn_in_container(tmp_path, monkeypatch, "S-81")
        container.start_error = RuntimeError("cannot start")
        _wait_until(lambda: container.removed, timeout=10.0)

    assert "Sandbox sync-back for S-81 failed: cannot start" in caplog.text
    assert _synced_subjects(host, "S-81") == ""
    assert "S-81" not in spawner._sandbox_owned_sessions  # pyright: ignore[reportPrivateUsage]


def test_shared_session_is_not_restarted_after_an_exec_timeout(tmp_path: Path) -> None:
    """A session this spawner does not destroy stays stopped after a timeout."""
    container = _FakeContainer(clone_root=tmp_path, bundle_dir=tmp_path)
    shared = DockerSandboxSession(
        session_id="sbx-shared", container=container, workdir="/workspace", base_env={}, default_timeout=1
    )
    spawner, adapter = _build_spawner(tmp_path, session=shared)
    ended = threading.Event()

    def _record(event: str, **_kwargs: object) -> None:
        if event == "sandbox.exec_end":
            ended.set()

    spawner._emit_sandbox_audit = _record  # type: ignore[method-assign]
    _spawn_one(spawner, adapter, "S-83")
    handle = spawner._sandbox_exec_handles["S-83"]  # pyright: ignore[reportPrivateUsage]

    assert ended.wait(10.0)
    assert isinstance(handle.future.exception(), TimeoutError)
    # A sync-back asked for by any other path leaves it stopped as well.
    spawner._sync_back_sandbox_work(shared, "S-83")  # pyright: ignore[reportPrivateUsage]
    assert container.calls == ["kill"]
    assert not container.running


def test_kill_after_an_exec_timeout_retrieves_commits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A kill that gets there before the exit callback restarts the container too."""
    spawner, agent_session, container, host = _spawn_in_container(tmp_path, monkeypatch, "S-82")
    handle = spawner._sandbox_exec_handles["S-82"]  # pyright: ignore[reportPrivateUsage]
    in_callback, release = threading.Event(), threading.Event()

    def _hold_exec_end(*_args: object, **_kwargs: object) -> None:
        if threading.current_thread().name.startswith("sandbox-exec-"):
            in_callback.set()
            release.wait(10.0)

    monkeypatch.setattr(spawner, "_emit_sandbox_audit", _hold_exec_end)
    try:
        assert in_callback.wait(10.0)
        assert handle.future.done()
        spawner._kill_local(agent_session)  # pyright: ignore[reportPrivateUsage]
        assert _synced_subjects(host, "S-82").splitlines()[0] == "work before the limit"
        assert container.calls == ["kill", "start", "remove"]
    finally:
        release.set()


# ---------------------------------------------------------------------------
# The exec limit lies past anything the orchestrator can allow
# ---------------------------------------------------------------------------


class _LimitRecordingSession(_FakeSession):
    """Records the exec limit the agent command is given."""

    agent_limits: list[int | None]

    async def exec(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        if cmd[0] != "git":
            self.agent_limits.append(timeout)
        return await super().exec(cmd, cwd=cwd, env=env, timeout=timeout, stdin=stdin)


def _agent_exec_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    budget_s: int,
    manifest_limit_s: int | None = None,
    backend_name: str = "docker",
    driver: type[Orchestrator] | type[MultiCellOrchestrator] | None = Orchestrator,
) -> int | None:
    """The exec limit of the agent command in one per-spawn session.

    *driver* is built around the spawner the way a run builds it.
    """
    backend = _FakeBackend(tmp_path)
    session_obj = _LimitRecordingSession(backend_name=backend_name, root=tmp_path)
    session_obj.agent_limits = []

    async def _create(manifest: object, options: dict[str, object] | None = None) -> _FakeSession:
        del manifest, options
        return session_obj

    monkeypatch.setattr(backend, "create", _create)
    spawner, adapter = _build_spawner_with_backend(tmp_path, backend=backend)
    if driver is not None:
        driver(OrchestratorConfig(server_url="http://testserver"), spawner, tmp_path)
    if manifest_limit_s is not None:
        manifest = WorkspaceManifest(root=str(tmp_path), timeout_seconds=manifest_limit_s)
        monkeypatch.setattr(spawner, "_sandbox_manifest_factory", lambda: manifest)
    spawner._spawn_via_sandbox_session(  # pyright: ignore[reportPrivateUsage]
        session_id="S-90",
        prompt="do the thing",
        spawn_cwd=tmp_path,
        model_config=ModelConfig("sonnet", "high"),
        mcp_config=None,
        session=AgentSession(id="S-90", role="backend", timeout_s=budget_s),
        adapter=adapter,
    )
    _wait_until(lambda: backend.destroyed)
    assert len(session_obj.agent_limits) == 1
    return session_obj.agent_limits[0]


@pytest.mark.parametrize(
    ("budget_s", "limit_s"),
    [
        (1800, 6000),  # extended while the agent heartbeats, up to 5400 s
        (3600, 6000),
        (7200, 7800),  # above the cap: never extended
    ],
)
def test_agent_exec_limit_is_later_than_the_runtime_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget_s: int, limit_s: int
) -> None:
    """The orchestrator's own limit acts first; the exec limit only backs it up."""
    assert _agent_exec_limit(tmp_path, monkeypatch, budget_s=budget_s) == limit_s


@pytest.mark.parametrize("driver", [MultiCellOrchestrator, None])
def test_agent_exec_limit_is_kept_where_nothing_reaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: type[MultiCellOrchestrator] | None
) -> None:
    """Multi-cell and bare spawners have no other stop for a hung agent."""
    assert _agent_exec_limit(tmp_path, monkeypatch, budget_s=1800, driver=driver) is None


def test_agent_exec_limit_set_in_the_manifest_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``None`` leaves the session on the limit its manifest set."""
    assert _agent_exec_limit(tmp_path, monkeypatch, budget_s=3600, manifest_limit_s=900) is None


def test_agent_exec_limit_is_left_to_other_backends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Some backends also bound the sandbox's lifetime by the manifest."""
    assert _agent_exec_limit(tmp_path, monkeypatch, budget_s=3600, backend_name="e2b") is None
