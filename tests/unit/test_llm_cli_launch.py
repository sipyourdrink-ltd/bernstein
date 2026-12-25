"""How the internal LLM starts an AI CLI for planning, judge and review prompts.

A fake CLI on ``PATH`` records where it ran, its arguments and which of a few
variable *names* it could see. No values are recorded and no real CLI runs.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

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
    assert _value_of(argv, "--disable") == "shell_tool"
    assert {"--skip-git-repo-check", "--ignore-rules", "--ephemeral"} <= set(argv)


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
