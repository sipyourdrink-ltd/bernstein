"""How the internal LLM starts an AI CLI for planning, judge and review prompts.

A fake CLI on ``PATH`` records where it ran, its arguments and which of a few
variable *names* it could see. No values are recorded and no real CLI runs.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from bernstein.core.routing import llm
from bernstein.core.routing.llm import _call_cli_provider

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform == "win32", reason="the fake CLIs are shebang scripts"),
]

_CANARY = "BERNSTEIN_TEST_CANARY"
_SIGN_IN = {
    "claude": "ANTHROPIC_API_KEY",
    "codex": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "qwen": "DASHSCOPE_API_KEY",
    "aider": "ANTHROPIC_API_KEY",
    "goose": "OPENAI_API_KEY",
    "some-other-cli": "OPENAI_API_KEY",
}
_PROBED = (_CANARY, "HOME", "HTTPS_PROXY", "BERNSTEIN_AUTH_TOKEN", "BERNSTEIN_HOOK_SECRET", "MY_GATEWAY_KEY")

_FAKE = """#!{python}
import json, os, sys
cwd = os.getcwd()
files = {{name: open(name).read() for name in os.listdir(cwd) if os.path.isfile(name)}}
seen = {{
    "cwd": cwd,
    "entries": sorted(os.listdir(cwd)),
    "files": files,
    "argv": sys.argv[1:],
    "names": [n for n in {probed} if n in os.environ],
    "goose_mode": os.environ.get("GOOSE_MODE"),
    "mentions_off": os.environ.get("CLAUDE_CODE_DISABLE_FILE_MENTIONS"),
    "stdin": sys.stdin.read(),
}}
open({record}, "w").write(json.dumps(seen))
print("ok")
"""


@pytest.fixture
def launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Return ``run(provider) -> what the fake CLI saw``, started from a project directory."""
    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "seen.json"
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    for name in (*_PROBED, *_SIGN_IN.values()):
        if name != "HOME":
            monkeypatch.setenv(name, "test-placeholder")
    monkeypatch.delenv("BERNSTEIN_ALLOWED_API_KEY_ENVS", raising=False)

    async def run(provider: str) -> dict[str, Any]:
        fake = bin_dir / provider
        probed = (*_PROBED, *_SIGN_IN.values())
        fake.write_text(_FAKE.format(python=sys.executable, probed=probed, record=repr(str(record))), encoding="utf-8")
        fake.chmod(0o755)
        assert await _call_cli_provider("review this", "some-model", provider) == "ok"
        seen: dict[str, Any] = json.loads(record.read_text(encoding="utf-8"))
        seen["project"] = str(project)
        return seen

    return run


@pytest.mark.parametrize("provider", sorted(_SIGN_IN))
async def test_cli_runs_in_a_temporary_directory_outside_the_project(launch: Any, provider: str) -> None:
    seen = await launch(provider)

    assert Path(seen["cwd"]).resolve() != Path(seen["project"]).resolve()
    assert Path(seen["project"]).resolve() not in Path(seen["cwd"]).resolve().parents
    assert set(seen["entries"]) <= {"deny-tools.toml"}
    assert not Path(seen["cwd"]).exists()
    assert seen["stdin"] == ""


@pytest.mark.parametrize("provider", sorted(_SIGN_IN))
async def test_cli_gets_a_filtered_environment_that_keeps_its_sign_in(launch: Any, provider: str) -> None:
    names = set((await launch(provider))["names"])

    assert not names & {_CANARY, "BERNSTEIN_AUTH_TOKEN", "BERNSTEIN_HOOK_SECRET", "MY_GATEWAY_KEY"}
    assert {_SIGN_IN[provider], "HOME", "HTTPS_PROXY"} <= names


async def test_operator_declared_key_names_are_passed(launch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BERNSTEIN_ALLOWED_API_KEY_ENVS", "MY_GATEWAY_KEY")

    assert "MY_GATEWAY_KEY" in (await launch("codex"))["names"]


def _value_of(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


async def test_claude_has_no_tools_and_no_project_configuration(launch: Any) -> None:
    argv = (await launch("claude"))["argv"]

    assert _value_of(argv, "--tools") == ""
    assert _value_of(argv, "--setting-sources") == "user"
    assert _value_of(argv, "--permission-mode") == "dontAsk"
    assert json.loads(_value_of(argv, "--settings"))["disableAllHooks"] is True
    assert "--strict-mcp-config" in argv
    assert _value_of(argv, "--model") == "some-model"
    assert "review this" in argv


async def test_codex_runs_non_interactively_read_only_without_a_shell_tool(launch: Any) -> None:
    argv = (await launch("codex"))["argv"]

    assert argv[:2] == ["exec", "review this"]
    assert _value_of(argv, "--sandbox") == "read-only"
    disabled = {argv[i + 1] for i, arg in enumerate(argv) if arg == "--disable"}
    assert {"shell_tool", "apps", "plugins", "multi_agent", "view_image", "browser_use", "computer_use"} <= disabled
    assert {"--skip-git-repo-check", "--ignore-rules", "--ephemeral"} <= set(argv)
    assert "goals" in disabled
    configured = {argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"}
    assert {'web_search="disabled"', "tools.experimental_request_user_input.enabled=false"} <= configured


async def test_gemini_is_given_a_policy_that_denies_every_tool(launch: Any) -> None:
    seen = await launch("gemini")
    argv = seen["argv"]

    assert Path(_value_of(argv, "--policy")).name == "deny-tools.toml"
    assert 'toolName = "*"' in seen["files"]["deny-tools.toml"]
    assert 'decision = "deny"' in seen["files"]["deny-tools.toml"]
    assert _value_of(argv, "--approval-mode") == "default"
    assert _value_of(argv, "-p") == "review this"


async def test_qwen_does_not_auto_approve_and_may_call_no_tools(launch: Any) -> None:
    argv = (await launch("qwen"))["argv"]

    assert not {"-y", "--yolo"} & set(argv)
    assert argv[0] == "review this"
    assert _value_of(argv, "--approval-mode") == "default"
    assert _value_of(argv, "--max-tool-calls") == "0"
    assert "--safe-mode" in argv


async def test_aider_only_answers(launch: Any) -> None:
    argv = (await launch("aider"))["argv"]

    assert _value_of(argv, "--chat-mode") == "ask"
    assert {"--no-git", "--no-suggest-shell-commands", "--no-detect-urls"} <= set(argv)
    assert "--yes-always" not in argv


async def test_goose_runs_in_chat_mode_without_a_session(launch: Any) -> None:
    seen = await launch("goose")

    assert seen["goose_mode"] == "chat"
    assert seen["argv"][:3] == ["run", "--text", "review this"]
    assert "--no-session" in seen["argv"]


async def test_claude_gets_no_file_mentions_whatever_the_parent_says(
    launch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_FILE_MENTIONS", "0")
    monkeypatch.setenv("BERNSTEIN_ALLOWED_API_KEY_ENVS", "CLAUDE_CODE_DISABLE_FILE_MENTIONS")

    seen = await launch("claude")

    settings = json.loads(_value_of(seen["argv"], "--settings"))
    assert seen["mentions_off"] == "1"
    assert settings["env"]["CLAUDE_CODE_DISABLE_FILE_MENTIONS"] == "1"
    assert settings["permissions"]["blockReadsOutsideWorkingDirectories"] is True


@pytest.mark.parametrize(
    ("provider", "name"),
    [
        ("gemini", "GOOGLE_GEMINI_BASE_URL"),
        ("gemini", "GOOGLE_VERTEX_BASE_URL"),
        ("gemini", "NODE_USE_SYSTEM_CA"),
        ("qwen", "NODE_USE_SYSTEM_CA"),
        ("claude", "CLAUDE_CODE_SKIP_BEDROCK_AUTH"),
        ("claude", "CLAUDE_CODE_SKIP_VERTEX_AUTH"),
        ("claude", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH"),
        ("claude", "CLAUDE_CODE_USE_MANTLE"),
        ("claude", "CLAUDE_CODE_USE_ANTHROPIC_AWS"),
        ("claude", "ANTHROPIC_AWS_WORKSPACE_ID"),
        ("claude", "VERTEX_REGION_CLAUDE_EXAMPLE"),
        ("claude", "AWS_ROLE_ARN"),
        ("aider", "AWS_WEB_IDENTITY_TOKEN_FILE"),
        ("goose", "AWS_CONTAINER_CREDENTIALS_FULL_URI"),
        ("claude", "AWS_CA_BUNDLE"),
        ("claude", "CLAUDE_CODE_SKIP_MANTLE_AUTH"),
        ("claude", "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH"),
        ("claude", "ANTHROPIC_BEDROCK_MANTLE_BASE_URL"),
        ("claude", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD"),
        ("claude", "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH"),
        ("claude", "ANTHROPIC_GOOGLE_CLOUD_BASE_URL"),
        ("claude", "ANTHROPIC_GOOGLE_CLOUD_PROJECT"),
        ("claude", "ANTHROPIC_GOOGLE_CLOUD_LOCATION"),
        ("claude", "ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID"),
        ("claude", "ANTHROPIC_DEFAULT_OPUS_MODEL"),
        ("claude", "ANTHROPIC_DEFAULT_SONNET_MODEL"),
        ("claude", "ANTHROPIC_DEFAULT_HAIKU_MODEL"),
        ("claude", "ANTHROPIC_DEFAULT_FABLE_MODEL"),
        ("claude", "ANTHROPIC_BEDROCK_REGION_PREFIX"),
        ("codex", "CODEX_CA_CERTIFICATE"),
        ("codex", "CODEX_ACCESS_TOKEN"),
    ],
)
async def test_variables_that_select_the_endpoint_or_sign_in_are_passed(
    monkeypatch: pytest.MonkeyPatch, provider: str, name: str
) -> None:
    monkeypatch.setenv(name, "test-placeholder")

    assert name in llm._cli_env(provider)


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _cli_with_a_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, parent_stays: bool) -> Path:
    """A fake CLI whose child keeps the output pipes open; returns the child's pid file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "child.pid"
    fake = bin_dir / "claude"
    lines = ["#!/bin/sh", "sleep 30 &", f"echo $! > {pid_file}"]
    if parent_stays:
        lines.append("wait")
    fake.write_text("\n".join(lines) + "\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    return pid_file


async def _assert_gone(pid_file: Path) -> None:
    pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while _running(pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not _running(pid)


@pytest.mark.parametrize("parent_stays", [True, False], ids=["cli_running", "cli_exited"])
async def test_a_timeout_ends_the_children_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent_stays: bool
) -> None:
    pid_file = _cli_with_a_child(tmp_path, monkeypatch, parent_stays=parent_stays)
    monkeypatch.setattr(llm, "_CLI_TIMEOUT_SECONDS", 1)
    started = time.monotonic()

    with pytest.raises(RuntimeError, match="timed out"):
        await _call_cli_provider("review this", "some-model", "claude")

    assert time.monotonic() - started < 10
    await _assert_gone(pid_file)


async def test_a_cancelled_call_ends_the_children_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid_file = _cli_with_a_child(tmp_path, monkeypatch, parent_stays=True)
    task = asyncio.create_task(_call_cli_provider("review this", "some-model", "claude"))
    while not (pid_file.exists() and pid_file.read_text(encoding="utf-8").strip()):
        await asyncio.sleep(0.05)
    started = time.monotonic()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert time.monotonic() - started < 10
    await _assert_gone(pid_file)
