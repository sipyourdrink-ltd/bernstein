"""An agent reaches the task server with its own task-scoped token only.

The operator token opens every route for every task, so it stays with the
processes the operator runs. A spawned agent gets the token issued for its
tasks, which the CLI and the MCP bridge present, and a separate secret that
signs hook events and nothing else.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import AgentSession, ModelConfig, OrchestratorConfig, Task
from click.testing import CliRunner
from starlette.testclient import TestClient

from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.adapters.claude import ClaudeCodeAdapter
from bernstein.adapters.env_isolation import build_filtered_env
from bernstein.cli.commands.task_cmd import task_group
from bernstein.cli.commands.worker_cmd import WorkerLoop
from bernstein.cli.helpers import ServerAuthError
from bernstein.core.agents.agent_lifecycle import _handle_dead_agent
from bernstein.core.agents.in_process_agent import InProcessAgent
from bernstein.core.agents.spawner_core import AgentSpawner
from bernstein.core.orchestration.multi_cell import MultiCellOrchestrator
from bernstein.core.run_auth_token import auth_headers, persist_run_auth_token
from bernstein.core.security.auth import decode_jwt_unverified
from bernstein.core.server.server_app import create_app
from bernstein.core.server.webhook_signatures import sign_hmac_sha256

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = pytest.mark.auth_enabled

_OPERATOR_TOKEN = "operator-token-for-tests"
_OPERATOR = {"Authorization": f"Bearer {_OPERATOR_TOKEN}"}
_AGENT_TOKEN = "BERNSTEIN_AGENT_TOKEN"
_SIGNATURE_HEADER = "X-Bernstein-Hook-Signature-256"


class _RecordingAdapter(CLIAdapter):
    """Builds the environment a real adapter would hand its process."""

    def __init__(self, before_env: Callable[[], object] | None = None) -> None:
        self.spawned: dict[str, dict[str, str]] = {}
        self.prompts: dict[str, str] = {}
        self._before_env = before_env

    def spawn(
        self,
        *,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
        timeout_seconds: int = 1800,
        task_scope: str = "medium",
        budget_multiplier: float = 1.0,
        system_addendum: str = "",
    ) -> SpawnResult:
        if self._before_env is not None:
            self._before_env()
        self.spawned[session_id] = build_filtered_env()
        self.prompts[session_id] = prompt
        return SpawnResult(pid=os.getpid(), log_path=workdir / "agent.log", proc=None)

    def name(self) -> str:
        return "recording"


@pytest.fixture(autouse=True)
def _operator_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each test as the orchestrator process: operator token in the environment."""
    for key in list(os.environ):
        if key.startswith("BERNSTEIN_") and key != "BERNSTEIN_AUDIT_KEY_PATH":
            monkeypatch.delenv(key)
    monkeypatch.setenv("BERNSTEIN_AUTH_TOKEN", _OPERATOR_TOKEN)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def server(tmp_path: Path) -> TestClient:
    app = create_app(jsonl_path=tmp_path / ".sdd" / "runtime" / "tasks.jsonl", auth_token=_OPERATOR_TOKEN)
    app.state.workdir = tmp_path
    return TestClient(app, raise_server_exceptions=False)


def _spawner(workdir: Path, adapter: CLIAdapter, **kwargs: Any) -> AgentSpawner:
    templates = workdir / "templates" / "roles"
    templates.mkdir(parents=True, exist_ok=True)
    return AgentSpawner(
        adapter=adapter,
        templates_dir=templates,
        workdir=workdir,
        use_worktrees=False,
        default_model="test-model",
        **kwargs,
    )


def _task(task_id: str) -> Task:
    return Task(id=task_id, title="Work", description="Do the work.", role="backend")


def _create_task(server: TestClient, title: str) -> str:
    body = {"title": title, "description": "Do the work.", "role": "backend"}
    return str(server.post("/tasks", json=body, headers=_OPERATOR).json()["id"])


def _become_agent(env: dict[str, str], cwd: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give this process the BERNSTEIN_* variables and directory the agent has."""
    for key in list(os.environ):
        if key.startswith("BERNSTEIN_"):
            monkeypatch.delenv(key)
    for key, value in env.items():
        if key.startswith("BERNSTEIN_"):
            monkeypatch.setenv(key, value)
    cwd.mkdir(exist_ok=True)
    monkeypatch.chdir(cwd)


def _only(adapter: _RecordingAdapter) -> tuple[str, dict[str, str]]:
    [(session_id, env)] = adapter.spawned.items()
    return session_id, env


def _claims(env: dict[str, str]) -> dict[str, Any]:
    return decode_jwt_unverified(env[_AGENT_TOKEN]) or {}


# ---------------------------------------------------------------------------
# What the agent is given
# ---------------------------------------------------------------------------


def test_agent_env_has_its_own_token_and_not_the_operator_token(tmp_path: Path) -> None:
    adapter = _RecordingAdapter()
    _spawner(tmp_path, adapter).spawn_for_tasks([_task("T-1")])

    session_id, env = _only(adapter)
    assert "BERNSTEIN_AUTH_TOKEN" not in env
    assert _OPERATOR_TOKEN not in env.values()
    assert _claims(env)["sid"] == session_id
    assert _claims(env)["task_ids"] == ["T-1"]
    token_file = tmp_path / ".sdd" / "runtime" / "agent_tokens" / f"{session_id}.token"
    assert env[_AGENT_TOKEN] == token_file.read_text(encoding="utf-8")
    assert _OPERATOR_TOKEN not in adapter.prompts[session_id]
    assert "$BERNSTEIN_AUTH_TOKEN" not in adapter.prompts[session_id]


def test_agent_cli_finishes_its_own_task_and_no_other(
    tmp_path: Path, server: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    own, other = _create_task(server, "own"), _create_task(server, "other")
    adapter = _RecordingAdapter()
    _spawner(tmp_path, adapter).spawn_for_tasks([_task(own)])
    _, env = _only(adapter)

    _become_agent(env, tmp_path / "worktree", monkeypatch)
    headers = auth_headers()

    refused = server.post(f"/tasks/{other}/cancel", json={"reason": "x"}, headers=headers)
    assert refused.status_code == 403
    assert server.get(f"/tasks/{other}", headers=_OPERATOR).json()["status"] == "open"
    done = server.post(f"/tasks/{own}/complete", json={"result_summary": "Did the work."}, headers=headers)
    assert done.status_code == 200, done.text


def test_resumed_agent_gets_a_token_for_its_task(tmp_path: Path) -> None:
    adapter = _RecordingAdapter()
    worktree = tmp_path / "preserved"
    worktree.mkdir()
    _spawner(tmp_path, adapter).spawn_for_resume([_task("T-9")], worktree_path=worktree, changed_files=[])

    session_id, env = _only(adapter)
    assert "BERNSTEIN_AUTH_TOKEN" not in env
    assert _claims(env)["sid"] == session_id
    assert _claims(env)["task_ids"] == ["T-9"]
    assert "## Task Server Authentication" in adapter.prompts[session_id]


def test_token_outlives_an_agent_allowed_to_run_longer_than_four_hours(tmp_path: Path) -> None:
    adapter = _RecordingAdapter()
    spawner = _spawner(tmp_path, adapter)
    ten_hours = 10 * 3600
    spawner.set_max_agent_runtime_s(ten_hours)
    spawner.spawn_for_tasks([_task("T-1")])

    _, env = _only(adapter)
    assert _claims(env)["exp"] > time.time() + ten_hours


# ---------------------------------------------------------------------------
# One agent never receives another agent's token
# ---------------------------------------------------------------------------


def _finishes(spawner: AgentSpawner, session: AgentSession) -> None:
    spawner.reap_completed_agent(session, skip_merge=True)


def _is_killed(spawner: AgentSpawner, session: AgentSession) -> None:
    spawner.kill(session)


def _crashes(spawner: AgentSpawner, session: AgentSession) -> None:
    orch = MagicMock(_spawner=spawner, _workdir=spawner._workdir, _crash_counts={})
    _handle_dead_agent(orch, session, {})


def _crashes_in_a_cell(spawner: AgentSpawner, session: AgentSession) -> None:
    cells = MultiCellOrchestrator(OrchestratorConfig(), spawner, spawner._workdir)
    with patch.object(spawner, "check_alive", return_value=False):
        cells._reap_dead_workers(MagicMock(workers=[session]), MagicMock())


@pytest.mark.parametrize("end", [_finishes, _is_killed, _crashes, _crashes_in_a_cell])
def test_token_ends_with_its_agent(
    tmp_path: Path, server: TestClient, end: Callable[[AgentSpawner, AgentSession], None]
) -> None:
    own = _create_task(server, "own")
    adapter = _RecordingAdapter()
    spawner = _spawner(tmp_path, adapter)
    session = spawner.spawn_for_tasks([_task(own)])
    agent = {"Authorization": f"Bearer {adapter.spawned[session.id][_AGENT_TOKEN]}"}
    assert server.get(f"/tasks/{own}", headers=agent).status_code == 200

    session.pid = None
    end(spawner, session)

    assert server.get(f"/tasks/{own}", headers=agent).status_code == 401
    assert not list((tmp_path / ".sdd").rglob("*.token"))


def _spawn_on_a_worker(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, task_id: str, *, withheld: bool
) -> tuple[WorkerLoop, dict[str, str]]:
    """Return a cluster worker that runs the task, and the environment of its agent."""
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=workdir, check=True)
    subprocess.run(["git", *identity, "commit", "-q", "--allow-empty", "-m", "seed"], cwd=workdir, check=True)
    adapter = _RecordingAdapter()
    monkeypatch.setattr("bernstein.adapters.registry.get_adapter", lambda _name: adapter)
    monkeypatch.setenv("BERNSTEIN_SERVER_URL", "")
    worker = WorkerLoop(
        server_url="http://central:8052",
        name="node",
        auth_token=_OPERATOR_TOKEN,
        adapter="recording",
        workdir=workdir,
        withhold_agent_token=withheld,
    )
    task = {"id": task_id, "title": "Work", "description": "Do the work.", "role": "backend", "model": "test-model"}
    assert worker._spawn_agent(task)
    return worker, _only(adapter)[1]


@pytest.mark.parametrize("withheld", [False, True])
def test_worker_agent_reports_with_the_workers_token_unless_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, withheld: bool
) -> None:
    """A central server on another machine accepts no token that this worker issues."""
    _, env = _spawn_on_a_worker(tmp_path, monkeypatch, "T-1", withheld=withheld)

    assert "BERNSTEIN_AUTH_TOKEN" not in env
    assert (env[_AGENT_TOKEN] == _OPERATOR_TOKEN) is not withheld


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX child reaping")
def test_token_ends_with_its_agent_on_a_worker(
    tmp_path: Path, server: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server knows this worker's tokens: both run in the same directory."""
    own = _create_task(server, "own")
    worker, env = _spawn_on_a_worker(tmp_path, monkeypatch, own, withheld=True)
    agent = {"Authorization": f"Bearer {env[_AGENT_TOKEN]}"}
    assert server.get(f"/tasks/{own}", headers=agent).status_code == 200

    # Not a child of this process, which the worker reads as an agent that is gone.
    worker._active_tasks[own] = os.getpid()
    assert worker._reap_finished()

    assert server.get(f"/tasks/{own}", headers=agent).status_code == 401
    assert not list((tmp_path / ".sdd").rglob("*.token"))


def test_concurrent_spawns_keep_their_own_tokens(tmp_path: Path) -> None:
    barrier = threading.Barrier(2, timeout=30)
    adapter = _RecordingAdapter(before_env=barrier.wait)
    spawner = _spawner(tmp_path, adapter)
    threads = [threading.Thread(target=spawner.spawn_for_tasks, args=([_task(f"T-{n}")],)) for n in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert len(adapter.spawned) == 2
    for session_id, env in adapter.spawned.items():
        assert _claims(env)["sid"] == session_id


def test_agent_whose_token_could_not_be_issued_gets_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _RecordingAdapter()
    spawner = _spawner(tmp_path, adapter)
    spawner.spawn_for_tasks([_task("T-1")])
    first, _ = _only(adapter)

    monkeypatch.setattr(spawner, "_issue_agent_token", MagicMock(side_effect=RuntimeError("disk full")))
    spawner.spawn_for_tasks([_task("T-2")])

    [second] = set(adapter.spawned) - {first}
    assert _AGENT_TOKEN not in adapter.spawned[second]
    assert "BERNSTEIN_AUTH_TOKEN" not in adapter.spawned[second]


def test_in_process_backend_passes_the_token_to_its_thread(tmp_path: Path) -> None:
    from bernstein.adapters.env_isolation import agent_token_scope, use_agent_token

    adapter = _RecordingAdapter()
    backend = InProcessAgent(adapter, tmp_path)
    with agent_token_scope():
        use_agent_token("token-of-s-1")
        backend.run(prompt="p", workdir=tmp_path, model_config=ModelConfig("m", "low"), session_id="s-1")
    deadline = time.monotonic() + 10
    while "s-1" not in adapter.spawned and time.monotonic() < deadline:
        time.sleep(0.01)

    assert adapter.spawned["s-1"][_AGENT_TOKEN] == "token-of-s-1"


# ---------------------------------------------------------------------------
# Which token a client presents
# ---------------------------------------------------------------------------


def test_every_client_presents_the_agent_token_before_the_operator_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bernstein.mcp import remote_transport, routine_tools
    from bernstein.mcp import server as mcp_server

    persist_run_auth_token(tmp_path, _OPERATOR_TOKEN)
    clients = (
        auth_headers,
        mcp_server._auth_headers,
        routine_tools._auth_headers,
        remote_transport._task_server_auth_headers,
    )
    assert [client() for client in clients] == [_OPERATOR] * len(clients)

    monkeypatch.setenv(_AGENT_TOKEN, "agent-token")
    assert [client() for client in clients] == [{"Authorization": "Bearer agent-token"}] * len(clients)


@pytest.mark.parametrize("name", [_AGENT_TOKEN, "BERNSTEIN_AUTH_TOKEN"])
def test_a_refused_completion_says_whose_token_it_was(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    for known in (_AGENT_TOKEN, "BERNSTEIN_AUTH_TOKEN"):
        monkeypatch.delenv(known, raising=False)
    monkeypatch.setenv(name, "refused")
    monkeypatch.setattr("bernstein.cli.commands.task_cmd.server_post", MagicMock(side_effect=ServerAuthError(403)))

    result = CliRunner().invoke(task_group, ["complete", "T-1", "--summary", "Did the work."])

    assert result.exit_code == 1
    assert ("rejected this agent's token" in result.output) is (name == _AGENT_TOKEN)


def test_launching_a_nested_server_drops_the_inherited_agent_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bernstein.core.server.server_launch import _resolve_auth_token

    monkeypatch.setenv(_AGENT_TOKEN, "token-for-the-outer-server")
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN")

    token = _resolve_auth_token(tmp_path)

    assert auth_headers() == {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Hook events have their own secret
# ---------------------------------------------------------------------------


def _post_hook(server: TestClient, body: bytes, signature: str) -> int:
    headers = {"Content-Type": "application/json", _SIGNATURE_HEADER: signature}
    return server.post("/hooks/backend-1", content=body, headers=headers).status_code


@pytest.mark.skipif(sys.platform == "win32", reason="the hook command needs a POSIX shell")
def test_injected_hook_command_signs_with_the_agents_secret(
    tmp_path: Path, server: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs the exact command Claude Code runs, with ``curl`` recording its arguments."""
    ClaudeCodeAdapter._inject_hooks_config(tmp_path, "backend-1")
    settings = json.loads((tmp_path / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    env = build_filtered_env()
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "curl"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CURL_ARGS"\n', encoding="utf-8")
    stub.chmod(0o755)
    recorded = tmp_path / "curl-args"
    body = json.dumps({"hook_event_name": "Stop"}).encode()

    subprocess.run(
        ["sh", "-c", command],
        input=body,
        env={**env, "PATH": f"{stub_dir}{os.pathsep}{env['PATH']}", "CURL_ARGS": str(recorded)},
        check=True,
        timeout=30,
    )

    [signature] = [
        line.partition(": ")[2]
        for line in recorded.read_text(encoding="utf-8").splitlines()
        if line.startswith(_SIGNATURE_HEADER)
    ]
    assert signature == sign_hmac_sha256(env["BERNSTEIN_HOOK_SECRET"], body)
    assert _post_hook(server, body, signature) == 200


@pytest.mark.skipif(sys.platform == "win32", reason="the hook command needs a POSIX shell")
@pytest.mark.parametrize("prefix", ["", "(stdin)= ", "SHA2-256(stdin)= "], ids=["libressl", "openssl-1", "openssl-3"])
def test_injected_hook_command_reads_every_openssl_output_format(tmp_path: Path, prefix: str) -> None:
    """LibreSSL prints the bare digest; OpenSSL puts a label in front of it."""
    ClaudeCodeAdapter._inject_hooks_config(tmp_path, "backend-1")
    settings = json.loads((tmp_path / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    env = build_filtered_env()
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    for name, script in {
        "curl": 'printf "%s\\n" "$@" > "$CURL_ARGS"',
        "openssl": f'cat > /dev/null; printf "%s\\n" "{prefix}0a1b2c"',
    }.items():
        stub = stub_dir / name
        stub.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        stub.chmod(0o755)
    recorded = tmp_path / "curl-args"

    subprocess.run(
        ["sh", "-c", command],
        input=b"{}",
        env={**env, "PATH": f"{stub_dir}{os.pathsep}{env['PATH']}", "CURL_ARGS": str(recorded)},
        check=True,
        timeout=30,
    )

    assert f"{_SIGNATURE_HEADER}: sha256=0a1b2c" in recorded.read_text(encoding="utf-8").splitlines()


def test_hook_secret_is_not_an_api_credential(server: TestClient) -> None:
    secret = build_filtered_env()["BERNSTEIN_HOOK_SECRET"]

    assert secret != _OPERATOR_TOKEN
    assert server.get("/tasks", headers={"Authorization": f"Bearer {secret}"}).status_code == 401


def test_configured_hook_secret_is_the_only_one_accepted(server: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BERNSTEIN_HOOK_SECRET", "configured-secret")
    body = json.dumps({"hook_event_name": "Stop"}).encode()

    assert build_filtered_env()["BERNSTEIN_HOOK_SECRET"] == "configured-secret"
    assert _post_hook(server, body, sign_hmac_sha256("configured-secret", body)) == 200
    assert _post_hook(server, body, sign_hmac_sha256(_OPERATOR_TOKEN, body)) == 401


def test_hook_signed_with_the_operator_token_still_verifies(server: TestClient) -> None:
    """Documented for hook senders the operator runs; its holder can call the API anyway."""
    body = json.dumps({"hook_event_name": "Stop"}).encode()

    assert _post_hook(server, body, sign_hmac_sha256(_OPERATOR_TOKEN, body)) == 200
    assert _post_hook(server, body, sign_hmac_sha256("wrong", body)) == 401


def test_no_hook_secret_without_an_operator_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN")

    assert "BERNSTEIN_HOOK_SECRET" not in build_filtered_env()
