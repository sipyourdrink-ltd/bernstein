"""Unit tests for ClaudeCodeAdapter spawn/kill/is_alive logic."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import ModelConfig

from bernstein.adapters.claude import (
    _RATE_LIMIT_CACHE_TTL,
    _RATE_LIMIT_COOLDOWN,
    ClaudeCodeAdapter,
    _resolve_env_vars,
    load_mcp_config,
)

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _make_popen_mock(pid: int) -> MagicMock:
    """Return a minimal Popen mock with a usable stdout."""
    m = MagicMock(spec=subprocess.Popen)
    m.pid = pid
    m.stdout = MagicMock()
    return m


@pytest.fixture(autouse=True)
def clean_adapter_state() -> Generator[None, None, None]:
    """Clear class-level proc dicts before and after every test."""
    ClaudeCodeAdapter._procs.clear()
    ClaudeCodeAdapter._wrapper_pids.clear()
    yield
    ClaudeCodeAdapter._procs.clear()
    ClaudeCodeAdapter._wrapper_pids.clear()


# ---------------------------------------------------------------------------
# spawn() - command-line argument construction
# ---------------------------------------------------------------------------


class TestSpawnCommandArgs:
    """spawn() builds the correct CLI invocation."""

    def _spawn(
        self,
        tmp_path: Path,
        model: str = "sonnet",
        effort: str = "high",
        mcp_config: dict | None = None,
    ) -> tuple[list[str], MagicMock, MagicMock]:
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=200)
        wrapper_mock = _make_popen_mock(pid=201)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]) as popen:
            adapter.spawn(
                prompt="do something",
                workdir=tmp_path,
                model_config=ModelConfig(model=model, effort=effort),
                session_id="sess-1",
                mcp_config=mcp_config,
            )
            claude_cmd: list[str] = popen.call_args_list[0].args[0]

        return claude_cmd, claude_mock, wrapper_mock

    @pytest.mark.parametrize(
        "short, full",
        [
            ("opus", "claude-opus-4-7"),
            ("opus-4-6", "claude-opus-4-6"),
            ("sonnet", "claude-sonnet-4-6"),
            ("haiku", "claude-haiku-4-5-20251001"),
        ],
    )
    def test_model_mapping(self, tmp_path: Path, short: str, full: str) -> None:
        cmd, _, __ = self._spawn(tmp_path, model=short)
        assert "--model" in cmd
        assert cmd[cmd.index("--model") + 1] == full

    def test_unknown_model_passed_through(self, tmp_path: Path) -> None:
        cmd, _, __ = self._spawn(tmp_path, model="gpt-5.4-mini")
        assert cmd[cmd.index("--model") + 1] == "gpt-5.4-mini"

    @pytest.mark.parametrize(
        "effort, expected_turns, expected_effort_flag",
        [
            # Default task_scope="medium" applies 1.5x multiplier to base turns
            ("max", str(int(100 * 1.5)), "max"),
            ("high", str(int(50 * 1.5)), "high"),
            ("medium", str(int(30 * 1.5)), "medium"),
            ("normal", str(int(25 * 1.5)), "medium"),
            ("low", str(int(15 * 1.5)), "low"),
        ],
    )
    def test_effort_and_max_turns(
        self, tmp_path: Path, effort: str, expected_turns: str, expected_effort_flag: str
    ) -> None:
        cmd, _, __ = self._spawn(tmp_path, effort=effort)

        assert "--effort" in cmd
        assert cmd[cmd.index("--effort") + 1] == expected_effort_flag

        assert "--max-turns" in cmd
        assert cmd[cmd.index("--max-turns") + 1] == expected_turns

    @pytest.mark.parametrize(
        "effort, scope, expected_turns",
        [
            # small scope = 1.0x base turns
            ("high", "small", str(int(50 * 1.0))),
            ("medium", "small", str(int(30 * 1.0))),
            # medium scope = 1.5x base turns
            ("high", "medium", str(int(50 * 1.5))),
            # large scope = 2.0x base turns
            ("high", "large", str(int(50 * 2.0))),
            ("max", "large", str(int(100 * 2.0))),
            ("low", "large", str(int(15 * 2.0))),
        ],
    )
    def test_scope_scales_max_turns(self, tmp_path: Path, effort: str, scope: str, expected_turns: str) -> None:
        """Task scope multiplies base turns: small=1.0x, medium=1.5x, large=2.0x."""
        adapter = ClaudeCodeAdapter()
        cmd = adapter._build_command(
            ModelConfig(model="sonnet", effort=effort),
            None,
            "do something",
            task_scope=scope,
        )
        assert cmd[cmd.index("--max-turns") + 1] == expected_turns

    def test_explicit_max_turns_used_verbatim(self, tmp_path: Path) -> None:
        """A positive explicit_max_turns bypasses scope/effort math and is used as-is."""
        adapter = ClaudeCodeAdapter()
        cmd = adapter._build_command(
            ModelConfig(model="sonnet", effort="high"),
            None,
            "do something",
            explicit_max_turns=7,
        )
        assert cmd[cmd.index("--max-turns") + 1] == "7"

    @pytest.mark.parametrize("bad_value", [0, -1, -100])
    def test_explicit_max_turns_non_positive_rejected(self, tmp_path: Path, bad_value: int) -> None:
        """0/negative explicit_max_turns must not reach the Claude CLI as --max-turns.

        Without this guard, a caller-supplied 0 or negative value sailed
        through verbatim to the CLI flag instead of failing fast.
        """
        adapter = ClaudeCodeAdapter()
        with pytest.raises(ValueError, match="positive integer"):
            adapter._build_command(
                ModelConfig(model="sonnet", effort="high"),
                None,
                "do something",
                explicit_max_turns=bad_value,
            )

    def test_fixed_flags_always_present(self, tmp_path: Path) -> None:
        cmd, _, __ = self._spawn(tmp_path)
        assert "--permission-mode" in cmd
        assert cmd[cmd.index("--permission-mode") + 1] == "bypassPermissions"
        assert "--output-format" in cmd
        assert cmd[cmd.index("--output-format") + 1] == "stream-json"
        assert "--verbose" in cmd

    def test_prompt_appended_last(self, tmp_path: Path) -> None:
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=300)
        wrapper_mock = _make_popen_mock(pid=301)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]) as popen:
            adapter.spawn(
                prompt="my-unique-prompt",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="sess-2",
            )
            cmd: list[str] = popen.call_args_list[0].args[0]

        assert "-p" in cmd
        assert cmd[cmd.index("-p") + 1] == "my-unique-prompt"

    def test_mcp_config_includes_user_servers_and_bridge(self, tmp_path: Path) -> None:
        mcp = {"mcpServers": {"my-server": {"command": "npx"}}}
        cmd, _, __ = self._spawn(tmp_path, mcp_config=mcp)

        assert "--mcp-config" in cmd
        parsed = json.loads(cmd[cmd.index("--mcp-config") + 1])
        # User's server is preserved
        assert "my-server" in parsed["mcpServers"]
        # Bernstein bridge is injected
        assert "bernstein" in parsed["mcpServers"]

    def test_bernstein_bridge_injected_when_no_user_mcp(self, tmp_path: Path) -> None:
        cmd, _, __ = self._spawn(tmp_path, mcp_config=None)
        assert "--mcp-config" in cmd
        assert "--strict-mcp-config" in cmd
        parsed = json.loads(cmd[cmd.index("--mcp-config") + 1])
        assert "bernstein" in parsed["mcpServers"]

    def test_strict_mcp_config_is_default_without_payload(self) -> None:
        cmd = ClaudeCodeAdapter()._build_command(
            ModelConfig(model="sonnet", effort="high"),
            None,
            "do something",
        )
        assert "--strict-mcp-config" in cmd

    def test_strict_mcp_config_rides_with_every_mcp_config(self, tmp_path: Path) -> None:
        """`--strict-mcp-config` is present and the payload is untouched (#5965).

        The flag stops Claude Code merging the servers it discovers itself
        (`claude mcp add` scopes, a repo's `.mcp.json`, plugins, connectors) on top
        of what bernstein passes. It does not filter the payload: the servers in it,
        including the bernstein bridge, all still reach the agent.
        """
        mcp = {"mcpServers": {"my-server": {"command": "npx"}}}
        cmd, _, __ = self._spawn(tmp_path, mcp_config=mcp)

        assert "--strict-mcp-config" in cmd
        parsed = json.loads(cmd[cmd.index("--mcp-config") + 1])
        assert {"my-server", "bernstein"} <= set(parsed["mcpServers"])
        assert parsed["mcpServers"]["my-server"] == {"command": "npx"}

    def test_bernstein_bridge_targets_the_package_entrypoint(self, tmp_path: Path) -> None:
        """The bridge spec must spawn a module that actually answers stdio (#4313).

        ``bernstein.mcp.server`` has no ``__main__`` guard, so ``-m
        bernstein.mcp.server`` imports it and exits 0 without ever starting
        the server. ``bernstein.mcp`` (``__main__.py``) is the entrypoint
        that calls ``run_stdio()``.
        """
        cmd, _, __ = self._spawn(tmp_path, mcp_config=None)
        parsed = json.loads(cmd[cmd.index("--mcp-config") + 1])
        bridge = parsed["mcpServers"]["bernstein"]
        assert bridge["args"] == ["-P", "-m", "bernstein.mcp"]

    def test_bernstein_bridge_spec_answers_initialize_over_stdio(self, tmp_path: Path) -> None:
        """Regression for #4313: subprocess round-trip, no orchestrator involved.

        Spawns the exact command+args the adapter injects for the bridge
        server as a real subprocess and checks it answers an ``initialize``
        request. This is what actually broke: the previous spec started a
        process that exited 0 without ever answering the handshake, so
        every agent's ``bernstein`` MCP server showed as disconnected.
        """
        cmd, _, __ = self._spawn(tmp_path, mcp_config=None)
        parsed = json.loads(cmd[cmd.index("--mcp-config") + 1])
        bridge = parsed["mcpServers"]["bernstein"]

        request = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "regression-test", "version": "1"},
                    },
                }
            )
            + "\n"
        )
        proc = subprocess.run(
            [bridge["command"], *bridge["args"]],
            input=request,
            capture_output=True,
            text=True,
            timeout=30,
        )

        assert proc.stdout.strip(), f"bridge server produced no stdout; stderr={proc.stderr}"
        response = json.loads(proc.stdout.splitlines()[0])
        assert response["id"] == 1
        assert response["result"]["serverInfo"]["name"] == "bernstein"


# ---------------------------------------------------------------------------
# spawn() - two-process pipeline wiring
# ---------------------------------------------------------------------------


class TestSpawnPipeline:
    """spawn() creates the correct two-Popen wrapper pipeline."""

    def test_two_popen_calls(self, tmp_path: Path) -> None:
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=400)
        wrapper_mock = _make_popen_mock(pid=401)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]) as popen:
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="s",
            )

        assert popen.call_count == 2

    def test_claude_proc_stdout_piped(self, tmp_path: Path) -> None:
        """First Popen (claude) must use stdout=PIPE."""
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=500)
        wrapper_mock = _make_popen_mock(pid=501)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]) as popen:
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="s",
            )

        first_call_kwargs = popen.call_args_list[0].kwargs
        assert first_call_kwargs.get("stdout") == subprocess.PIPE

    def test_wrapper_stdin_is_claude_stdout(self, tmp_path: Path) -> None:
        """Second Popen (wrapper) must receive claude_proc.stdout as its stdin."""
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=600)
        wrapper_mock = _make_popen_mock(pid=601)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]) as popen:
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="s",
            )

        second_call_kwargs = popen.call_args_list[1].kwargs
        assert second_call_kwargs.get("stdin") is claude_mock.stdout

    def test_claude_stdout_closed_after_spawn(self, tmp_path: Path) -> None:
        """claude_proc.stdout.close() must be called to allow SIGPIPE."""
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=700)
        wrapper_mock = _make_popen_mock(pid=701)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]):
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="s",
            )

        claude_mock.stdout.close.assert_called_once()

    def test_spawn_result_contains_claude_pid(self, tmp_path: Path) -> None:
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=800)
        wrapper_mock = _make_popen_mock(pid=801)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]):
            result = adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="s",
            )

        assert result.pid == 800

    def test_spawn_records_procs(self, tmp_path: Path) -> None:
        """Both _procs and _wrapper_pids are populated after spawn."""
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=900)
        wrapper_mock = _make_popen_mock(pid=901)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]):
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="s",
            )

        assert 900 in ClaudeCodeAdapter._procs
        assert ClaudeCodeAdapter._wrapper_pids[900] == 901

    def test_wrapper_uses_python_executable(self, tmp_path: Path) -> None:
        """Wrapper command uses the same Python interpreter as the current process."""
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=1000)
        wrapper_mock = _make_popen_mock(pid=1001)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]) as popen:
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="s",
            )

        wrapper_cmd = popen.call_args_list[1].args[0]
        assert wrapper_cmd[0] == sys.executable
        assert wrapper_cmd[1:3] == ["-P", "-c"]


# ---------------------------------------------------------------------------
# is_alive()
# ---------------------------------------------------------------------------


class TestIsAlive:
    """is_alive() correctly detects running vs terminated processes."""

    def test_true_when_poll_returns_none(self) -> None:
        adapter = ClaudeCodeAdapter()
        proc = MagicMock()
        proc.poll.return_value = None
        ClaudeCodeAdapter._procs[42] = proc

        assert adapter.is_alive(42) is True

    def test_false_when_poll_returns_returncode(self) -> None:
        adapter = ClaudeCodeAdapter()
        proc = MagicMock()
        proc.poll.return_value = 0
        ClaudeCodeAdapter._procs[43] = proc

        assert adapter.is_alive(43) is False

    def test_false_when_poll_returns_nonzero(self) -> None:
        adapter = ClaudeCodeAdapter()
        proc = MagicMock()
        proc.poll.return_value = 1
        ClaudeCodeAdapter._procs[44] = proc

        assert adapter.is_alive(44) is False

    def test_fallback_true_when_pid_not_tracked(self) -> None:
        """For un-tracked PIDs, falls back to process_alive(pid)."""
        adapter = ClaudeCodeAdapter()

        with patch("bernstein.adapters.claude.process_alive", return_value=True) as mock_alive:
            assert adapter.is_alive(9999) is True

        mock_alive.assert_called_once_with(9999)

    def test_fallback_false_when_process_not_alive(self) -> None:
        """Fallback returns False when process_alive returns False."""
        adapter = ClaudeCodeAdapter()

        with patch("bernstein.adapters.claude.process_alive", return_value=False):
            assert adapter.is_alive(9998) is False


# ---------------------------------------------------------------------------
# kill()
# ---------------------------------------------------------------------------


class TestKill:
    """kill() terminates both the claude process and the wrapper process."""

    def test_calls_reap_on_claude_process(self) -> None:
        adapter = ClaudeCodeAdapter()
        ClaudeCodeAdapter._procs[50] = MagicMock()
        ClaudeCodeAdapter._wrapper_pids[50] = 51

        with (
            patch("bernstein.adapters.claude.reap_process_group") as mock_reap,
            patch("bernstein.adapters.claude.kill_process_group_graceful"),
        ):
            adapter.kill(50)

        mock_reap.assert_called_once_with(50)

    def test_kills_wrapper_process(self) -> None:
        adapter = ClaudeCodeAdapter()
        ClaudeCodeAdapter._procs[60] = MagicMock()
        ClaudeCodeAdapter._wrapper_pids[60] = 61

        with (
            patch("bernstein.adapters.claude.reap_process_group"),
            patch("bernstein.adapters.claude.kill_process_group_graceful") as mock_kpg,
        ):
            adapter.kill(60)

        mock_kpg.assert_any_call(61)

    def test_removes_pid_from_tracking(self) -> None:
        adapter = ClaudeCodeAdapter()
        ClaudeCodeAdapter._procs[70] = MagicMock()
        ClaudeCodeAdapter._wrapper_pids[70] = 71

        with (
            patch("bernstein.adapters.claude.reap_process_group"),
            patch("bernstein.adapters.claude.kill_process_group_graceful"),
        ):
            adapter.kill(70)

        assert 70 not in ClaudeCodeAdapter._procs
        assert 70 not in ClaudeCodeAdapter._wrapper_pids

    def test_handles_failed_kill(self) -> None:
        """kill() must not raise if the claude process is already dead."""
        adapter = ClaudeCodeAdapter()
        ClaudeCodeAdapter._procs[80] = MagicMock()
        ClaudeCodeAdapter._wrapper_pids[80] = 81

        with (
            patch("bernstein.adapters.claude.reap_process_group"),
            patch("bernstein.adapters.claude.kill_process_group_graceful", return_value=False),
        ):
            adapter.kill(80)  # must not raise

    def test_handles_failed_wrapper_kill(self) -> None:
        """kill() must not raise if the wrapper process is already dead."""
        adapter = ClaudeCodeAdapter()
        ClaudeCodeAdapter._procs[90] = MagicMock()
        ClaudeCodeAdapter._wrapper_pids[90] = 91

        # Wrapper kill fails for wrapper pid (91); primary reap succeeds.
        with (
            patch("bernstein.adapters.claude.reap_process_group"),
            patch(
                "bernstein.adapters.claude.kill_process_group_graceful",
                return_value=False,
            ),
        ):
            adapter.kill(90)  # must not raise

    def test_kill_without_tracked_wrapper(self) -> None:
        """kill() works even if no wrapper PID was recorded."""
        adapter = ClaudeCodeAdapter()
        ClaudeCodeAdapter._procs[100] = MagicMock()
        # _wrapper_pids intentionally not set for pid 100

        with (
            patch("bernstein.adapters.claude.reap_process_group") as mock_reap,
            patch("bernstein.adapters.claude.kill_process_group_graceful") as mock_kpg,
        ):
            adapter.kill(100)

        # Only the main process group is reaped, no wrapper kill
        mock_reap.assert_called_once_with(100)
        mock_kpg.assert_not_called()


# ---------------------------------------------------------------------------
# load_mcp_config() - merge logic
# ---------------------------------------------------------------------------


class TestLoadMcpConfigMerge:
    """load_mcp_config() correctly merges global and project-level MCP configs."""

    def test_project_wins_on_name_conflict(self, tmp_path: Path) -> None:
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        (claude_dir / "mcp.json").write_text(json.dumps({"mcpServers": {"tool": {"command": "old-command"}}}))

        with patch("bernstein.adapters.claude.Path.home", return_value=tmp_path):
            result = load_mcp_config(project_servers={"tool": {"command": "new-command"}})

        assert result is not None
        assert result["mcpServers"]["tool"]["command"] == "new-command"

    def test_both_sources_merged_without_conflict(self, tmp_path: Path) -> None:
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        (claude_dir / "mcp.json").write_text(json.dumps({"mcpServers": {"global-tool": {"command": "g"}}}))

        with patch("bernstein.adapters.claude.Path.home", return_value=tmp_path):
            result = load_mcp_config(project_servers={"project-tool": {"command": "p"}})

        assert result is not None
        assert "global-tool" in result["mcpServers"]
        assert "project-tool" in result["mcpServers"]

    def test_returns_none_when_no_servers(self, tmp_path: Path) -> None:
        with patch("bernstein.adapters.claude.Path.home", return_value=tmp_path):
            assert load_mcp_config() is None

    def test_env_vars_resolved_in_project_servers(self, tmp_path: Path) -> None:
        with (
            patch("bernstein.adapters.claude.Path.home", return_value=tmp_path),
            patch.dict(os.environ, {"MY_TOKEN": "tok-secret"}),
        ):
            result = load_mcp_config(project_servers={"srv": {"env": {"TOKEN": "${MY_TOKEN}"}}})

        assert result is not None
        assert result["mcpServers"]["srv"]["env"]["TOKEN"] == "tok-secret"


# ---------------------------------------------------------------------------
# _resolve_env_vars()
# ---------------------------------------------------------------------------


class TestResolveEnvVars:
    """_resolve_env_vars() expands ${VAR} references recursively."""

    def test_top_level_string(self) -> None:
        with patch.dict(os.environ, {"KEY": "value"}):
            assert _resolve_env_vars("${KEY}") == "value"

    def test_missing_var_returns_original(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            assert _resolve_env_vars("${MISSING}") == "${MISSING}"

    def test_nested_dict(self) -> None:
        with patch.dict(os.environ, {"TOKEN": "abc123"}):
            result = _resolve_env_vars({"outer": {"inner": "${TOKEN}"}})
        assert result == {"outer": {"inner": "abc123"}}

    def test_list_items(self) -> None:
        with patch.dict(os.environ, {"A": "1", "B": "2"}):
            result = _resolve_env_vars(["${A}", "literal", "${B}"])
        assert result == ["1", "literal", "2"]

    def test_non_env_string_unchanged(self) -> None:
        assert _resolve_env_vars("plain") == "plain"

    def test_non_string_scalars_unchanged(self) -> None:
        assert _resolve_env_vars(42) == 42
        assert _resolve_env_vars(True) is True
        assert _resolve_env_vars(None) is None


# ---------------------------------------------------------------------------
# spawn() - missing CLI binary / PermissionError
# ---------------------------------------------------------------------------


class TestSpawnMissingBinary:
    """ClaudeCodeAdapter.spawn() raises RuntimeError when 'claude' binary is missing."""

    def test_file_not_found_raises_runtime_error(self, tmp_path: Path) -> None:
        adapter = ClaudeCodeAdapter()
        with (
            patch(
                "bernstein.adapters.claude.subprocess.Popen",
                side_effect=FileNotFoundError("No such file or directory: 'claude'"),
            ),
            pytest.raises(RuntimeError, match="not found in PATH"),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="claude-missing",
            )

    def test_permission_error_raises_runtime_error(self, tmp_path: Path) -> None:
        adapter = ClaudeCodeAdapter()
        with (
            patch(
                "bernstein.adapters.claude.subprocess.Popen",
                side_effect=PermissionError("Permission denied"),
            ),
            pytest.raises(RuntimeError, match="[Pp]ermission"),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="claude-perm",
            )


# ---------------------------------------------------------------------------
# _wrapper_script() - completion marker (CRITICAL-002)
# ---------------------------------------------------------------------------


class TestWrapperScriptCompletionMarker:
    """_wrapper_script() generates completion marker code when completion_path is set."""

    def test_completion_path_generates_open_call(self) -> None:
        """When completion_path is provided, the script writes the marker on result event."""
        script = ClaudeCodeAdapter._wrapper_script(
            session_id="s1",
            completion_path="/tmp/completed/s1",
        )
        assert "/tmp/completed/s1" in script
        assert "open(" in script

    def test_no_completion_path_omits_marker_code(self) -> None:
        """When completion_path is empty, no marker code is generated."""
        script = ClaudeCodeAdapter._wrapper_script(session_id="s2")
        assert "completed" not in script.lower() or "completion" not in script.lower()

    def test_completion_marker_written_on_result_event(self, tmp_path: Path) -> None:
        """End-to-end: wrapper script writes structured JSON marker when result JSON is piped in."""
        marker_path = tmp_path / "completed" / "test-session"
        marker_path.parent.mkdir(parents=True)

        script = ClaudeCodeAdapter._wrapper_script(
            session_id="test-session",
            completion_path=str(marker_path),
        )

        result_json = json.dumps(
            {
                "type": "result",
                "result": "All tasks done",
                "subtype": "success",
                "total_cost_usd": 0.12,
                "num_turns": 5,
                "duration_ms": 3200,
            }
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            input=result_json + "\n",
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert proc.returncode == 0
        assert marker_path.exists()
        marker = json.loads(marker_path.read_text())
        assert marker["result"] == "All tasks done"
        assert marker["subtype"] == "success"
        assert marker["cost_usd"] == pytest.approx(0.12)
        assert marker["turns"] == 5
        assert marker["duration_ms"] == 3200

    def test_completion_marker_not_written_on_assistant_event(self, tmp_path: Path) -> None:
        """Wrapper does NOT write completion marker for assistant events."""
        marker_path = tmp_path / "completed" / "test-session-2"
        marker_path.parent.mkdir(parents=True)

        script = ClaudeCodeAdapter._wrapper_script(
            session_id="test-session-2",
            completion_path=str(marker_path),
        )

        assistant_json = json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "working..."}]},
            }
        )
        subprocess.run(
            [sys.executable, "-c", script],
            input=assistant_json + "\n",
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert not marker_path.exists()

    @pytest.mark.parametrize(
        "status",
        [
            {"is_error": True, "api_error_status": 529},
            {"is_error": False, "terminal_reason": "aborted_streaming"},
            {"is_error": False, "api_error_status": None, "terminal_reason": "completed"},
        ],
    )
    def test_completion_marker_preserves_explicit_terminal_status(self, tmp_path: Path, status: dict) -> None:
        marker = tmp_path / "completion"
        script = ClaudeCodeAdapter._wrapper_script(completion_path=str(marker))
        event = {"type": "result", "subtype": "success", "result": "partial answer", **status}
        proc = subprocess.run(
            [sys.executable, "-c", script],
            input=json.dumps(event) + "\n",
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert proc.returncode == 0
        payload = json.loads(marker.read_text())
        assert payload["subtype"] == "success"
        for name, value in status.items():
            assert payload[name] == value


# ---------------------------------------------------------------------------
# _wrapper_script() - tool_use input truncation (#6120)
# ---------------------------------------------------------------------------


class TestWrapperScriptToolInputTruncation:
    """_wrapper_script() logs tool_use input up to BERNSTEIN_LOG_INPUT_CHARS."""

    def _run_with_command(self, script: str, command: str, env: dict[str, str]) -> str:
        tool_use_json = json.dumps(
            {
                "type": "assistant",
                "message": {
                    "message": {},
                    "content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}],
                },
            }
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            input=tool_use_json + "\n",
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    def test_default_limit_keeps_a_500_char_command_intact(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("BERNSTEIN_LOG_INPUT_CHARS", raising=False)
        command = "x" * 500
        script = ClaudeCodeAdapter._wrapper_script(session_id="s1")

        stdout = self._run_with_command(script, command, env=os.environ.copy())

        assert command in stdout

    def test_configured_limit_cuts_a_500_char_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BERNSTEIN_LOG_INPUT_CHARS", "50")
        command = "x" * 500
        script = ClaudeCodeAdapter._wrapper_script(session_id="s2")

        stdout = self._run_with_command(script, command, env=os.environ.copy())

        assert command not in stdout
        expected_cut = str({"command": command})[:50]
        assert expected_cut in stdout

    def test_invalid_value_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BERNSTEIN_LOG_INPUT_CHARS", "unlimited")
        command = "x" * 500
        script = ClaudeCodeAdapter._wrapper_script(session_id="s3")

        stdout = self._run_with_command(script, command, env=os.environ.copy())

        # Should not crash and should use default (2000) so full command is logged
        assert command in stdout

    def test_zero_value_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BERNSTEIN_LOG_INPUT_CHARS", "0")
        command = "x" * 500
        script = ClaudeCodeAdapter._wrapper_script(session_id="s4")

        stdout = self._run_with_command(script, command, env=os.environ.copy())

        # Should not crash and should use default (2000) so full command is logged
        assert command in stdout

    def test_negative_value_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BERNSTEIN_LOG_INPUT_CHARS", "-100")
        command = "x" * 500
        script = ClaudeCodeAdapter._wrapper_script(session_id="s5")

        stdout = self._run_with_command(script, command, env=os.environ.copy())

        # Should not crash and should use default (2000) so full command is logged
        assert command in stdout


# ---------------------------------------------------------------------------
# is_rate_limited() - pre-spawn rate limit detection (CRITICAL-003)
# ---------------------------------------------------------------------------


class TestIsRateLimited:
    """ClaudeCodeAdapter.is_rate_limited() probes for provider throttling."""

    def _make_run_result(self, *, stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["claude", "--version"], returncode=returncode, stdout="", stderr=stderr
        )

    def test_not_rate_limited_when_probe_returns_clean(self) -> None:
        adapter = ClaudeCodeAdapter()
        with patch("bernstein.adapters.claude.subprocess.run", return_value=self._make_run_result()):
            assert adapter.is_rate_limited() is False

    def test_rate_limited_when_stderr_contains_hit_your_limit(self) -> None:
        adapter = ClaudeCodeAdapter()
        result = self._make_run_result(stderr="Error: You've hit your limit for today", returncode=1)
        with patch("bernstein.adapters.claude.subprocess.run", return_value=result):
            assert adapter.is_rate_limited() is True

    def test_rate_limited_when_stderr_contains_rate_limit(self) -> None:
        adapter = ClaudeCodeAdapter()
        result = self._make_run_result(stderr="rate limit exceeded, try again later", returncode=1)
        with patch("bernstein.adapters.claude.subprocess.run", return_value=result):
            assert adapter.is_rate_limited() is True

    def test_cooldown_persists_without_re_probing(self) -> None:
        adapter = ClaudeCodeAdapter()
        result = self._make_run_result(stderr="You've hit your limit")
        with patch("bernstein.adapters.claude.subprocess.run", return_value=result) as mock_run:
            assert adapter.is_rate_limited() is True
            # Second call should NOT invoke subprocess again - cached cooldown
            assert adapter.is_rate_limited() is True
            assert mock_run.call_count == 1

    def test_cooldown_expires_after_duration(self) -> None:
        adapter = ClaudeCodeAdapter()
        result_limited = self._make_run_result(stderr="hit your limit")
        result_ok = self._make_run_result()
        with patch("bernstein.adapters.claude.subprocess.run", side_effect=[result_limited, result_ok]):
            assert adapter.is_rate_limited() is True
            # Simulate cooldown expiry
            adapter._rate_limit_until = time.time() - 1
            adapter._rate_limit_checked_at = 0.0
            assert adapter.is_rate_limited() is False

    def test_cached_negative_result_avoids_repeated_probes(self) -> None:
        adapter = ClaudeCodeAdapter()
        result_ok = self._make_run_result()
        with patch("bernstein.adapters.claude.subprocess.run", return_value=result_ok) as mock_run:
            assert adapter.is_rate_limited() is False
            # Immediate second call should use cache
            assert adapter.is_rate_limited() is False
            assert mock_run.call_count == 1

    def test_cache_expires_after_ttl(self) -> None:
        adapter = ClaudeCodeAdapter()
        result_ok = self._make_run_result()
        with patch("bernstein.adapters.claude.subprocess.run", return_value=result_ok) as mock_run:
            assert adapter.is_rate_limited() is False
            # Expire the cache
            adapter._rate_limit_checked_at = time.time() - _RATE_LIMIT_CACHE_TTL - 1
            assert adapter.is_rate_limited() is False
            assert mock_run.call_count == 2

    def test_probe_timeout_allows_spawning(self) -> None:
        adapter = ClaudeCodeAdapter()
        with patch(
            "bernstein.adapters.claude.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="claude", timeout=5),
        ):
            assert adapter.is_rate_limited() is False

    def test_probe_file_not_found_allows_spawning(self) -> None:
        adapter = ClaudeCodeAdapter()
        with patch(
            "bernstein.adapters.claude.subprocess.run",
            side_effect=FileNotFoundError("claude not found"),
        ):
            assert adapter.is_rate_limited() is False

    def test_cooldown_duration_matches_constant(self) -> None:
        adapter = ClaudeCodeAdapter()
        result = self._make_run_result(stderr="hit your limit")
        before = time.time()
        with patch("bernstein.adapters.claude.subprocess.run", return_value=result):
            adapter.is_rate_limited()
        assert adapter._rate_limit_until >= before + _RATE_LIMIT_COOLDOWN - 1


# ---------------------------------------------------------------------------
# _build_command() - --append-system-prompt support
# ---------------------------------------------------------------------------


class TestBuildCommandSystemAddendum:
    """_build_command() correctly handles the system_addendum parameter."""

    def _build(
        self,
        *,
        system_addendum: str = "",
        prompt: str = "do the task",
        model: str = "sonnet",
        effort: str = "high",
    ) -> list[str]:
        adapter = ClaudeCodeAdapter()
        return adapter._build_command(
            ModelConfig(model=model, effort=effort),
            None,
            prompt,
            system_addendum=system_addendum,
        )

    def test_append_system_prompt_present_when_addendum_provided(self) -> None:
        cmd = self._build(system_addendum="Check signals every 60s")
        assert "--append-system-prompt" in cmd
        idx = cmd.index("--append-system-prompt")
        assert cmd[idx + 1] == "Check signals every 60s"

    def test_append_system_prompt_absent_when_addendum_empty(self) -> None:
        cmd = self._build(system_addendum="")
        assert "--append-system-prompt" not in cmd

    def test_append_system_prompt_absent_by_default(self) -> None:
        adapter = ClaudeCodeAdapter()
        cmd = adapter._build_command(
            ModelConfig(model="sonnet", effort="high"),
            None,
            "some prompt",
        )
        assert "--append-system-prompt" not in cmd

    def test_append_system_prompt_before_user_prompt(self) -> None:
        """--append-system-prompt must appear before -p in the command."""
        cmd = self._build(system_addendum="orchestration context", prompt="task goal")
        asp_idx = cmd.index("--append-system-prompt")
        p_idx = cmd.index("-p")
        assert asp_idx < p_idx, "--append-system-prompt should precede -p"

    def test_user_prompt_unchanged_when_addendum_provided(self) -> None:
        """The -p prompt must not be contaminated by the system addendum."""
        cmd = self._build(system_addendum="signals and heartbeat", prompt="fix the bug")
        p_idx = cmd.index("-p")
        assert cmd[p_idx + 1] == "fix the bug"

    def test_multiline_addendum_preserved(self) -> None:
        """Multi-line orchestration instructions should be passed verbatim."""
        addendum = "## Signal files\nCheck every 60s.\n## Completion protocol\ncurl -X POST ...\n"
        cmd = self._build(system_addendum=addendum)
        idx = cmd.index("--append-system-prompt")
        assert cmd[idx + 1] == addendum


# ---------------------------------------------------------------------------
# Context-compaction policy (recorded in the replay fingerprint)
# ---------------------------------------------------------------------------


class TestCompactionPolicy:
    """apply_compaction_policy requests best-effort suppression + records policy.

    The load-bearing replay guarantee is that the compaction policy state is
    recorded in the step fingerprint, so a compaction-driven divergence is
    detected and attributable. In deterministic-record / hermetic-replay mode
    the adapter additionally emits a best-effort request to suppress the CLI's
    client-side auto-compaction. These tests pin that policy and the recorded
    policy flag.
    """

    def test_suppression_env_var_is_the_recognized_cli_name(self) -> None:
        # The suppression request must target the CLI's recognized
        # auto-compaction variable, not an invented name that no consumer
        # honours (which would make the request a silent no-op).
        from bernstein.adapters.claude import _DISABLE_COMPACTION_ENV

        assert _DISABLE_COMPACTION_ENV == "DISABLE_AUTO_COMPACT"

    def test_default_mode_leaves_env_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bernstein.adapters.claude import (
            _DISABLE_COMPACTION_ENV,
            apply_compaction_policy,
        )

        monkeypatch.delenv("BERNSTEIN_DETERMINISTIC_SEED", raising=False)
        monkeypatch.delenv("BERNSTEIN_REPLAY_RUN_ID", raising=False)
        env: dict[str, str] = {}
        disabled = apply_compaction_policy(env)
        assert disabled is False
        assert _DISABLE_COMPACTION_ENV not in env

    def test_record_mode_requests_suppression(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bernstein.adapters.claude import (
            _DISABLE_COMPACTION_ENV,
            apply_compaction_policy,
        )

        monkeypatch.setenv("BERNSTEIN_DETERMINISTIC_SEED", "42")
        monkeypatch.delenv("BERNSTEIN_REPLAY_RUN_ID", raising=False)
        env: dict[str, str] = {}
        disabled = apply_compaction_policy(env)
        assert disabled is True
        assert env[_DISABLE_COMPACTION_ENV] == "1"

    def test_replay_mode_requests_suppression(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bernstein.adapters.claude import (
            _DISABLE_COMPACTION_ENV,
            apply_compaction_policy,
        )

        monkeypatch.delenv("BERNSTEIN_DETERMINISTIC_SEED", raising=False)
        monkeypatch.setenv("BERNSTEIN_REPLAY_RUN_ID", "run-123")
        env: dict[str, str] = {}
        disabled = apply_compaction_policy(env)
        assert disabled is True
        assert env[_DISABLE_COMPACTION_ENV] == "1"

    def test_spawn_records_compaction_disabled_in_deterministic_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BERNSTEIN_DETERMINISTIC_SEED", "7")
        monkeypatch.delenv("BERNSTEIN_REPLAY_RUN_ID", raising=False)
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=1200)
        wrapper_mock = _make_popen_mock(pid=1201)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]):
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="sess-det",
            )

        sidecar = tmp_path / ".sdd" / "runtime" / "compaction" / "sess-det.json"
        assert sidecar.exists()
        payload = json.loads(sidecar.read_text())
        assert payload["compaction_enabled"] is False

    def test_spawn_records_compaction_enabled_outside_deterministic_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BERNSTEIN_DETERMINISTIC_SEED", raising=False)
        monkeypatch.delenv("BERNSTEIN_REPLAY_RUN_ID", raising=False)
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=1300)
        wrapper_mock = _make_popen_mock(pid=1301)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]):
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="sess-live",
            )

        sidecar = tmp_path / ".sdd" / "runtime" / "compaction" / "sess-live.json"
        assert sidecar.exists()
        payload = json.loads(sidecar.read_text())
        assert payload["compaction_enabled"] is True

    def test_spawn_forwards_disable_flag_to_process_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # The policy must affect the built REQUEST: the disable var has to land
        # in the child process env the CLI runs with, not just the sidecar.
        from bernstein.adapters.claude import _DISABLE_COMPACTION_ENV

        monkeypatch.setenv("BERNSTEIN_DETERMINISTIC_SEED", "9")
        monkeypatch.delenv("BERNSTEIN_REPLAY_RUN_ID", raising=False)
        adapter = ClaudeCodeAdapter()
        claude_mock = _make_popen_mock(pid=1400)
        wrapper_mock = _make_popen_mock(pid=1401)

        with patch("bernstein.adapters.claude.subprocess.Popen", side_effect=[claude_mock, wrapper_mock]) as popen:
            adapter.spawn(
                prompt="p",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="sess-env",
            )

        child_env = popen.call_args_list[0].kwargs.get("env")
        assert child_env is not None
        assert child_env.get(_DISABLE_COMPACTION_ENV) == "1"
