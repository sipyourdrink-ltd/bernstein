"""Focused tests for preflight checks."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.preflight import (
    _check_api_key,
    _check_binary,
    _check_port_free,
    _preflight_auto_mode,
    preflight_checks,
)


def test_check_binary_exits_with_actionable_error_when_missing() -> None:
    """_check_binary raises SystemExit when the requested CLI binary is not in PATH."""
    error = MagicMock()

    with (
        patch("bernstein.core.orchestration.preflight.shutil.which", return_value=None),
        patch("bernstein.cli.errors.BernsteinError", return_value=error),
        pytest.raises(SystemExit),
    ):
        _check_binary("codex")

    error.print.assert_called_once()


def test_check_api_key_accepts_codex_login_without_env_key() -> None:
    """_check_api_key accepts Codex when CLI login is already active."""
    with (
        patch.dict(os.environ, {}, clear=True),
        patch("bernstein.core.orchestration.preflight._codex_has_auth", return_value=(True, "ChatGPT login")),
    ):
        _check_api_key("codex")


@pytest.mark.parametrize(
    ("returncode", "status", "authenticated"),
    [
        (0, '{"loggedIn": true}', True),
        (1, '{"loggedIn": false}', False),
        (0, '{"loggedIn": false}', False),
        (0, '{"loggedIn": "true"}', False),
        (0, "unexpected output", False),
        (1, '{"loggedIn": true}', False),
    ],
)
def test_check_api_key_requires_claude_login_status(returncode: int, status: str, authenticated: bool) -> None:
    from bernstein.core.orchestration.preflight import _get_api_key_error

    def probe(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "2.1.352 (Claude Code)", "")
        return subprocess.CompletedProcess(command, returncode, status, "")

    with (
        patch("bernstein.core.orchestration.preflight.shutil.which", return_value="/fixture/bin/claude"),
        patch("bernstein.core.orchestration.preflight.subprocess.run", side_effect=probe) as run,
    ):
        error = _get_api_key_error(
            "claude",
            env={"PATH": "/fixture/bin", "CLAUDE_CONFIG_DIR": "/fixture/alternate-profile"},
        )

    assert (error is None) is authenticated
    if error is not None:
        assert "claude auth login" in error[2]
    assert run.call_args.args[0] == ["/fixture/bin/claude", "auth", "status", "--json"]
    assert run.call_args.kwargs["env"] == {"PATH": "/fixture/bin"}


def test_check_api_key_accepts_claude_key_without_login_probe() -> None:
    with patch("bernstein.core.orchestration.preflight.subprocess.run") as probe:
        _check_api_key("claude", env={"ANTHROPIC_API_KEY": "fixture-only"})
    probe.assert_not_called()


def test_check_api_key_exits_for_qwen_without_supported_keys() -> None:
    """_check_api_key raises SystemExit when Qwen has none of its supported API keys configured."""
    error = MagicMock()

    with (
        patch.dict(os.environ, {}, clear=True),
        patch("bernstein.cli.errors.BernsteinError", return_value=error),
        pytest.raises(SystemExit),
    ):
        _check_api_key("qwen")

    error.print.assert_called_once()


def test_check_port_free_exits_when_bind_fails() -> None:
    """_check_port_free raises SystemExit when the chosen TCP port is already occupied."""
    fake_socket = MagicMock()
    fake_socket.__enter__.return_value = fake_socket
    fake_socket.bind.side_effect = OSError("in use")
    error = MagicMock()

    with (
        patch("bernstein.core.orchestration.preflight.socket.socket", return_value=fake_socket),
        patch("bernstein.cli.errors.port_in_use", return_value=error),
        pytest.raises(SystemExit),
    ):
        _check_port_free(8052)

    error.print.assert_called_once()


def test_preflight_checks_auto_mode_fails_when_no_agents_are_installed() -> None:
    """preflight_checks(auto) exits with SystemExit when discovery finds no available CLI agents."""
    discovery = SimpleNamespace(agents=[], warnings=[])

    with (
        patch("bernstein.core.orchestration.preflight._check_port_free"),
        patch("bernstein.core.agent_discovery.discover_agents_cached", return_value=discovery),
        pytest.raises(SystemExit),
    ):
        preflight_checks("auto", 8052)


def _fake_agent(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name, logged_in=True, available_models=["model-a"])


def _printed_lines(console: MagicMock) -> str:
    return " ".join(str(call.args[0]) for call in console.print.call_args_list)


def test_preflight_auto_mode_states_adapter_pin() -> None:
    """The startup line names an explicit BERNSTEIN_ADAPTER pin instead of claiming auto-routing."""
    discovery = SimpleNamespace(agents=[_fake_agent("claude"), _fake_agent("agy")], warnings=[])

    with (
        patch.dict(os.environ, {"BERNSTEIN_ADAPTER": "agy"}),
        patch("bernstein.core.agent_discovery.discover_agents_cached", return_value=discovery),
        patch("bernstein.core.orchestration.preflight.console") as console,
    ):
        _preflight_auto_mode()

    printed = _printed_lines(console)
    assert "Adapter pinned: agy." in printed
    assert "auto-routing" not in printed


def test_preflight_auto_mode_claims_auto_routing_without_pin() -> None:
    """Without an adapter pin, multi-agent discovery still advertises auto-routing."""
    discovery = SimpleNamespace(agents=[_fake_agent("claude"), _fake_agent("agy")], warnings=[])
    env = {k: v for k, v in os.environ.items() if k != "BERNSTEIN_ADAPTER"}

    with (
        patch.dict(os.environ, env, clear=True),
        patch("bernstein.core.agent_discovery.discover_agents_cached", return_value=discovery),
        patch("bernstein.core.orchestration.preflight.console") as console,
    ):
        _preflight_auto_mode()

    printed = _printed_lines(console)
    assert "Using auto-routing." in printed
    assert "Agy" in printed  # registry-discovered adapters reach the Found line
