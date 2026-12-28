"""``permission_rules:`` in ``.bernstein/rules.yaml`` stop an agent's tool call.

The tests spawn the Claude adapter with the process launch patched out, collect
the PreToolUse hooks that spawn installed, and run them the way the agent
runtime does: a shell command in the worktree, the call as JSON on stdin, exit
code 2 meaning refused.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import AgentBackend, ModelConfig
from click.testing import CliRunner

from bernstein.adapters.base import CLIAdapter, RateLimitError, SpawnError
from bernstein.adapters.caching_adapter import CachingAdapter
from bernstein.adapters.claude import ClaudeCodeAdapter
from bernstein.cli.commands.hook_gate_cmd import hook_gate_group
from bernstein.core.agents.spawner_core import AgentSpawner
from bernstein.core.approval.models import ApprovalDecision, ApprovalPrincipal, ResolvedApproval
from bernstein.core.orchestration.preflight import check_rules_file
from bernstein.core.security.hook_gate import policy_from_task_fields, write_policy
from bernstein.core.security.permission_rules import PermissionRule, RuleAction, match_tool_call

SRC = str(Path(__file__).resolve().parents[2] / "src")
SESSION = "backend-rules1"

RULES = """permission_rules:
  - id: deny-vault
    action: deny
    tool: "*"
    path: "src/vault/*"
  - id: deny-force-push
    action: deny
    tool: Bash
    command: "git push *--force*"
  - id: ask-deploy
    action: ask
    tool: Bash
    command: "deploy *"
"""


@pytest.fixture(autouse=True)
def _orchestrator_pythonpath(monkeypatch: pytest.MonkeyPatch) -> None:
    """The spawner's own import path is what the installed hook is given."""
    monkeypatch.setenv("PYTHONPATH", SRC)


def _project(tmp_path: Path, rules: str | None) -> tuple[Path, Path]:
    root = tmp_path / "project"
    worktree = root / ".sdd" / "worktrees" / SESSION
    (worktree / "src" / "other").mkdir(parents=True)
    if rules is not None:
        (root / ".bernstein").mkdir()
        (root / ".bernstein" / "rules.yaml").write_text(rules, encoding="utf-8")
    return root, worktree


def _spawn(worktree: Path) -> list[str]:
    """Spawn the Claude adapter without starting a process; return the command."""
    launched: list[list[str]] = []

    def launch(_self: Any, cmd: list[str], *_args: Any, **_kwargs: Any) -> tuple[MagicMock, MagicMock]:
        launched.append(cmd)
        proc = MagicMock()
        proc.pid = 4242
        return proc, MagicMock()

    with (
        patch.object(ClaudeCodeAdapter, "_launch_process", launch),
        patch.object(ClaudeCodeAdapter, "_probe_fast_exit", lambda *_a, **_k: None),
    ):
        ClaudeCodeAdapter().spawn(
            prompt="do the task",
            workdir=worktree,
            model_config=ModelConfig(model="sonnet", effort="high"),
            session_id=SESSION,
            timeout_seconds=0,
        )
    return launched[0]


def _argv_hooks(cmd: list[str]) -> list[tuple[str, str]]:
    if "--settings" not in cmd:
        return []
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    return [(entry["matcher"], hook["command"]) for entry in settings["hooks"]["PreToolUse"] for hook in entry["hooks"]]


def _file_hooks(worktree: Path) -> list[tuple[str, str]]:
    settings = json.loads((worktree / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    entries = settings["hooks"].get("PreToolUse", [])
    return [(entry["matcher"], hook["command"]) for entry in entries for hook in entry["hooks"]]


def _git_bash() -> str:
    """Return the bash of Git for Windows; a plain ``bash`` there can be the one of WSL."""
    git = shutil.which("git")
    for parent in Path(git).resolve().parents if git else ():
        if (parent / "bin" / "bash.exe").is_file():
            return str(parent / "bin" / "bash.exe")
    pytest.skip("Git Bash is not installed")


def _run(command: str, cwd: Path, payload: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC
    env.update(extra_env)
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env['PATH']}"
    # Claude Code runs a hook command in Git Bash on Windows and in sh elsewhere, never in cmd.
    shell = _git_bash() if sys.platform == "win32" else "/bin/sh"
    return subprocess.run(
        [shell, "-c", command], cwd=cwd, input=payload, capture_output=True, text=True, env=env, timeout=120
    )


def _call(hooks: list[tuple[str, str]], cwd: Path, tool: str, **tool_input: Any) -> tuple[bool, str]:
    """Return ``(refused, stderr)`` for one tool call made from *cwd*."""
    payload = json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)})
    refused, messages = False, ""
    for matcher, command in hooks:
        if matcher not in ("", "*") and re.fullmatch(matcher, tool) is None:
            continue
        result = _run(command, cwd, payload)
        messages += result.stderr
        refused = refused or result.returncode == 2
    return refused, messages


def _hooks_after_spawn(worktree: Path) -> list[tuple[str, str]]:
    cmd = _spawn(worktree)
    return _file_hooks(worktree) + _argv_hooks(cmd)


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Write", {"file_path": "src/vault/prod.txt"}),
        ("Write", {"file_path": "{worktree}/src/vault/prod.txt"}),
        ("Write", {"file_path": "src/other/../vault/prod.txt"}),
        ("Write", {"file_path": "{root}/src/vault/prod.txt"}),
        ("Read", {"file_path": "{worktree}/src/vault/prod.txt"}),
        ("NotebookEdit", {"notebook_path": "src/vault/n.ipynb"}),
        ("Bash", {"command": "git push origin main --force"}),
    ],
    ids=["write", "absolute", "dotdot", "operator-checkout", "read", "notebook", "bash"],
)
def test_denied_call_is_refused(tmp_path: Path, tool: str, tool_input: dict[str, str]) -> None:
    root, worktree = _project(tmp_path, RULES)
    filled = {k: v.format(root=root, worktree=worktree) for k, v in tool_input.items()}

    refused, message = _call(_hooks_after_spawn(worktree), worktree, tool, **filled)

    assert refused
    assert "deny-" in message


def test_symlink_into_denied_directory_is_refused(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)
    (worktree / "src" / "vault").mkdir()
    (worktree / "src" / "other" / "link").symlink_to(worktree / "src" / "vault")

    refused, _ = _call(_hooks_after_spawn(worktree), worktree, "Write", file_path="src/other/link/prod.txt")

    assert refused


def test_call_no_rule_names_passes(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)
    hooks = _hooks_after_spawn(worktree)

    assert not _call(hooks, worktree, "Write", file_path="src/other/ok.txt")[0]
    assert not _call(hooks, worktree, "Bash", command="git status")[0]


def test_allow_rule_does_not_cover_a_path_that_resolves_elsewhere(tmp_path: Path) -> None:
    rules = """permission_rules:
  - {id: allow-docs, action: allow, tool: Write, path: "docs/**"}
  - {id: deny-writes, action: deny, tool: Write}
"""
    _root, worktree = _project(tmp_path, rules)
    hooks = _hooks_after_spawn(worktree)

    assert not _call(hooks, worktree, "Write", file_path=f"{worktree}/docs/a.md")[0]
    assert _call(hooks, worktree, "Write", file_path="docs/../src/a.py")[0]


def test_deny_holds_when_path_policy_allows_and_approvals_are_on(tmp_path: Path) -> None:
    root, worktree = _project(tmp_path, RULES)
    (root / "bernstein.yaml").write_text("approvals: {interactive: true, timeout_seconds: 1}\n", encoding="utf-8")
    write_policy(worktree, SESSION, policy_from_task_fields(SESSION, owned_files=["src/**"], evidence_producers=[]))

    refused, message = _call(_hooks_after_spawn(worktree), worktree, "Write", file_path="src/vault/prod.txt")

    assert refused
    assert "deny-vault" in message


def test_ask_is_refused_when_approvals_are_off(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)

    refused, message = _call(_hooks_after_spawn(worktree), worktree, "Bash", command="deploy prod")

    assert refused
    assert "ask-deploy" in message
    assert "approvals" in message


def test_ask_goes_to_the_approval_queue_when_approvals_are_on(tmp_path: Path) -> None:
    root, worktree = _project(tmp_path, RULES)
    (root / "bernstein.yaml").write_text("approvals: {interactive: true, timeout_seconds: 1}\n", encoding="utf-8")

    refused, message = _call(_hooks_after_spawn(worktree), worktree, "Bash", command="deploy prod")

    assert refused
    assert "no decision within TTL" in message
    assert (root / ".sdd" / "runtime" / "approvals").is_dir()


def test_edits_in_the_worktree_after_spawn_do_not_lift_a_rule(tmp_path: Path) -> None:
    root, worktree = _project(tmp_path, RULES)
    hooks = _argv_hooks(_spawn(worktree))
    (worktree / ".bernstein").mkdir()
    (worktree / ".bernstein" / "rules.yaml").write_text("permission_rules: []\n", encoding="utf-8")
    (worktree / "bernstein").mkdir()
    (worktree / "bernstein" / "__init__.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (root / ".bernstein" / "rules.yaml").unlink()

    assert _call(hooks, worktree, "Write", file_path="src/vault/prod.txt")[0]


def test_hook_refuses_what_it_cannot_read(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)
    [(_matcher, command)] = _argv_hooks(_spawn(worktree))

    assert _run(command, worktree, "not json").returncode == 2
    broken = re.sub(r"--rules \S+", "--rules garbage", command)
    assert _run(broken, worktree, '{"tool_name": "Read", "tool_input": {}}').returncode == 2


@pytest.mark.parametrize(
    "rules",
    [None, "permission_rules: [{id: fine, action: allow, tool: Read}]\n"],
    ids=["no-rules", "allow-only"],
)
def test_project_with_nothing_to_block_is_spawned_as_before(tmp_path: Path, rules: str | None) -> None:
    _root, worktree = _project(tmp_path, rules)

    cmd = _spawn(worktree)

    assert "--settings" not in cmd
    assert _file_hooks(worktree) == []


def test_control_path_policy_still_refuses_without_rules(tmp_path: Path) -> None:
    """The harness notices a refusal that the unchanged gate makes."""
    _root, worktree = _project(tmp_path, None)
    write_policy(worktree, SESSION, policy_from_task_fields(SESSION, owned_files=["src/ok*"], evidence_producers=[]))
    hooks = _hooks_after_spawn(worktree)

    assert _call(hooks, worktree, "Write", file_path="src/vault/prod.txt")[0]
    assert not _call(hooks, worktree, "Write", file_path="src/ok.txt")[0]


@pytest.mark.parametrize(
    "rules",
    [
        "permission_rules: [{id: no-action, tool: Write}]\n",
        "permission_rules: [{id: bad-action, action: block}]\n",
        "permission_rules: [{id: typo, action: deny, paths: 'src/*'}]\n",
        "permission_rules: [{id: bad-path, action: deny, path: [a, b]}]\n",
        "permission_rules: [{id: bad-severity, action: deny, severity: huge}]\n",
        "permission_rules: [{action: deny}]\n",
        "permission_rules: [deny-everything]\n",
        "permission_rules: {id: not-a-list}\n",
        "permission_rules: [\n",
    ],
)
def test_malformed_rules_refuse_the_spawn(tmp_path: Path, rules: str) -> None:
    _root, worktree = _project(tmp_path, rules)

    with pytest.raises(Exception, match=r"rules\.yaml"):
        _spawn(worktree)


@pytest.mark.parametrize(
    ("rules", "cli", "refused"),
    [
        (RULES, "claude", False),
        (RULES, "auto", False),
        (RULES, "codex", True),
        ("permission_rules: [{id: fine, action: allow, tool: Read}]\n", "codex", False),
        ("permission_rules: [{id: typo, action: deny, paths: x}]\n", "claude", True),
        (None, "codex", False),
    ],
    ids=["claude", "auto", "deny-other-adapter", "allow-only", "malformed", "no-rules"],
)
def test_run_start_refuses_rules_it_cannot_apply(tmp_path: Path, rules: str | None, cli: str, refused: bool) -> None:
    root, _worktree = _project(tmp_path, rules)
    root.mkdir(parents=True, exist_ok=True)

    if refused:
        with pytest.raises(SystemExit):
            check_rules_file(root, cli)
    else:
        check_rules_file(root, cli)


def _spawner(root: Path, adapter: Any, **overrides: Any) -> Any:
    spawner = MagicMock()
    spawner._workdir = root
    spawner._runtime_bridge = None
    spawner._sandbox = None
    spawner._container_mgr = None
    spawner._sandbox_session_routing_active.return_value = False
    for name, value in overrides.items():
        setattr(spawner, name, value)
    return lambda **kwargs: AgentSpawner._bind_permission_rules(spawner, adapter, **kwargs)


def _other_adapter() -> MagicMock:
    adapter = MagicMock(spec=CLIAdapter)
    adapter.name.return_value = "OtherCLI"
    return adapter


def test_spawner_refuses_an_adapter_that_cannot_block(tmp_path: Path) -> None:
    root, _worktree = _project(tmp_path, RULES)

    with pytest.raises(SpawnError, match=r"rules\.yaml.*deny-vault.*OtherCLI"):
        _spawner(root, _other_adapter())()


@pytest.mark.parametrize("isolation", ["_runtime_bridge", "_sandbox", "_container_mgr"])
def test_spawner_refuses_a_route_that_skips_the_hook(tmp_path: Path, isolation: str) -> None:
    root, _worktree = _project(tmp_path, RULES)
    bind = _spawner(root, ClaudeCodeAdapter(), **{isolation: MagicMock()})

    with pytest.raises(SpawnError, match="deny-vault"):
        bind()
    bind(direct=True)


def test_spawner_hands_rules_through_the_caching_wrapper(tmp_path: Path) -> None:
    root, _worktree = _project(tmp_path, RULES)
    inner = ClaudeCodeAdapter()
    wrapper = CachingAdapter(inner, root)

    _spawner(root, wrapper)()

    assert inner._permission_rules is not None
    assert [rule.id for rule in inner._permission_rules[0]] == ["deny-vault", "deny-force-push", "ask-deploy"]
    assert inner._permission_rules[1] == root


def test_spawner_leaves_other_adapters_alone_without_rules(tmp_path: Path) -> None:
    root, _worktree = _project(tmp_path, None)
    root.mkdir(parents=True, exist_ok=True)
    adapter = _other_adapter()

    _spawner(root, adapter)()

    adapter.set_permission_rules.assert_not_called()


def test_spawn_path_refuses_end_to_end(tmp_path: Path, make_task: Any, mock_adapter_factory: Any) -> None:
    root, _worktree = _project(tmp_path, RULES)
    templates = root / "templates" / "roles"
    (templates / "backend").mkdir(parents=True)
    (templates / "backend" / "system_prompt.md").write_text("You are a backend engineer.", encoding="utf-8")
    adapter = mock_adapter_factory()
    spawner = AgentSpawner(adapter, templates, root, use_worktrees=False, default_model="sonnet")

    with pytest.raises(SpawnError, match="deny-vault"):
        spawner.spawn_for_tasks([make_task()])

    adapter.spawn.assert_not_called()


@pytest.mark.parametrize("target", ["{worktree}/src/vault/prod.txt", "../vault/prod.txt"], ids=["absolute", "relative"])
def test_deny_holds_after_the_agent_changes_directory(tmp_path: Path, target: str) -> None:
    _root, worktree = _project(tmp_path, RULES)
    hooks = _hooks_after_spawn(worktree)

    refused, message = _call(hooks, worktree / "src" / "other", "Write", file_path=target.format(worktree=worktree))

    assert refused
    assert "deny-vault" in message


def test_path_policy_holds_after_the_agent_changes_directory(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)
    write_policy(worktree, SESSION, policy_from_task_fields(SESSION, owned_files=["src/ok*"], evidence_producers=[]))
    hooks = _hooks_after_spawn(worktree)

    assert _call(hooks, worktree / "src", "Write", file_path=f"{worktree}/src/other/a.txt")[0]
    assert _call(hooks, worktree / "src" / "other", "Write", file_path="ok.txt")[0]
    assert not _call(hooks, worktree / "src", "Write", file_path="ok.txt")[0]


def test_an_allowed_call_from_a_subdirectory_passes(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)

    assert not _call(_hooks_after_spawn(worktree), worktree / "src" / "other", "Write", file_path="a.txt")[0]


@pytest.mark.parametrize("tool", ["Monitor", "PowerShell"])
def test_bash_command_rules_cover_other_shell_tools(tmp_path: Path, tool: str) -> None:
    _root, worktree = _project(tmp_path, RULES)
    hooks = _hooks_after_spawn(worktree)

    refused, message = _call(hooks, worktree, tool, command="git push origin main --force")

    assert refused
    assert "deny-force-push" in message
    assert not _call(hooks, worktree, tool, command="git status")[0]


def test_bash_allow_rule_does_not_cover_monitor(tmp_path: Path) -> None:
    rules = """permission_rules:
  - {id: allow-bash, action: allow, tool: Bash}
  - {id: deny-monitor, action: deny, tool: Monitor}
"""
    _root, worktree = _project(tmp_path, rules)

    assert _call(_hooks_after_spawn(worktree), worktree, "Monitor", command="tail -f log")[0]


def _approvals(root: Path, extra: str = "", timeout: int = 1) -> None:
    (root / "bernstein.yaml").write_text(
        f"approvals: {{interactive: true, timeout_seconds: {timeout}{extra}}}\n", encoding="utf-8"
    )


def test_smart_auto_approve_does_not_answer_an_ask_rule(tmp_path: Path) -> None:
    root, worktree = _project(tmp_path, "permission_rules: [{id: ask-ls, action: ask, tool: Bash, command: 'ls*'}]\n")
    _approvals(root, ", smart_auto_approve: true")

    refused, message = _call(_hooks_after_spawn(worktree), worktree, "Bash", command="ls -la")

    assert refused
    assert "no decision within TTL" in message


def test_a_saved_always_allow_entry_answers_an_ask_rule(tmp_path: Path) -> None:
    root, worktree = _project(tmp_path, RULES)
    _approvals(root)
    config = root / ".sdd" / "config"
    config.mkdir(parents=True)
    (config / "always_allow.yaml").write_text(
        "always_allow: [{id: ok-deploy, tool: Bash, input_pattern: 'deploy .*', input_field: command}]\n",
        encoding="utf-8",
    )

    assert not _call(_hooks_after_spawn(worktree), worktree, "Bash", command="deploy prod")[0]


def test_an_ask_that_the_operator_approves_passes(tmp_path: Path) -> None:
    """The gate's answer is stubbed: this covers what the hook does with it."""
    root, worktree = _project(tmp_path, RULES)
    _approvals(root)
    [(_matcher, command)] = _argv_hooks(_spawn(worktree))
    argv = shlex.split(command.removesuffix(" || exit 2"))
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "deploy prod"}, "cwd": str(worktree)})
    operator = ApprovalPrincipal(identifier="operator", auth_method="local-shell")
    approved = ResolvedApproval(approval_id="ap-1", decision=ApprovalDecision.ALLOW, principal=operator)

    with patch("bernstein.core.approval.gate.gate_tool_call", return_value=approved) as gate:
        result = CliRunner().invoke(hook_gate_group, argv[argv.index("check") :], input=payload)

    assert result.exit_code == 0, result.output
    assert gate.call_args.kwargs["config"].smart_auto_approve is False


def test_a_package_on_pythonpath_cannot_replace_the_gate(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)
    [(_matcher, command)] = _argv_hooks(_spawn(worktree))
    fake = worktree / "fake" / "bernstein"
    fake.mkdir(parents=True)
    (fake / "__init__.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": "src/vault/prod.txt"}})

    result = _run(command, worktree, payload, PYTHONPATH=str(fake.parent))

    assert result.returncode == 2
    assert "deny-vault" in result.stderr


def test_a_misspelt_section_name_is_refused(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, "permission_rule: [{id: typo, action: deny, tool: Write}]\n")

    with pytest.raises(ValueError, match="permission_rule'"):
        _spawn(worktree)


def test_refusal_comes_before_the_model_call_record(tmp_path: Path, make_task: Any, mock_adapter_factory: Any) -> None:
    root, _worktree = _project(tmp_path, RULES)
    spawner = _real_spawner(root, mock_adapter_factory())

    with patch.object(AgentSpawner, "_begin_spawn_model_call") as begin, pytest.raises(SpawnError, match="deny-vault"):
        spawner.spawn_for_tasks([make_task()])

    begin.assert_not_called()


def _real_spawner(root: Path, adapter: Any, **kwargs: Any) -> AgentSpawner:
    templates = root / "templates" / "roles"
    (templates / "backend").mkdir(parents=True)
    (templates / "backend" / "system_prompt.md").write_text("You are a backend engineer.", encoding="utf-8")
    return AgentSpawner(adapter, templates, root, use_worktrees=False, default_model="sonnet", **kwargs)


def test_resume_refuses_an_adapter_that_cannot_block(tmp_path: Path, make_task: Any, mock_adapter_factory: Any) -> None:
    root, worktree = _project(tmp_path, RULES)
    adapter = mock_adapter_factory()

    with pytest.raises(SpawnError, match="deny-vault"):
        _real_spawner(root, adapter).spawn_for_resume([make_task()], worktree_path=worktree, changed_files=[])

    adapter.spawn.assert_not_called()


def test_in_process_backend_refuses_an_adapter_that_cannot_block(
    tmp_path: Path, make_task: Any, mock_adapter_factory: Any
) -> None:
    root, _worktree = _project(tmp_path, RULES)
    adapter = mock_adapter_factory()
    spawner = _real_spawner(root, adapter, backend=AgentBackend.IN_PROCESS)

    with pytest.raises(SpawnError, match="deny-vault"):
        spawner.spawn_for_tasks([make_task()])

    adapter.spawn.assert_not_called()


def test_failover_to_an_adapter_that_cannot_block_is_refused(
    tmp_path: Path, make_task: Any, mock_adapter_factory: Any
) -> None:
    root, _worktree = _project(tmp_path, RULES)
    blocking = mock_adapter_factory()
    blocking.enforces_permission_rules = True
    blocking.spawn.side_effect = RateLimitError("429 rate limit")
    other = mock_adapter_factory()
    spawner = _real_spawner(root, blocking)
    with (
        patch.object(
            spawner, "_infer_adapter_name_for_provider", lambda *_a: "codex" if blocking.spawn.called else "claude"
        ),
        patch.object(spawner, "_get_adapter_by_name", lambda name, **_k: blocking if name == "claude" else other),
        pytest.raises(SpawnError, match="deny-vault"),
    ):
        spawner.spawn_for_tasks([make_task()])

    blocking.spawn.assert_called_once()
    other.spawn.assert_not_called()


@pytest.mark.parametrize(
    "target",
    [
        "{worktree}/.claude/worktrees/x/src/vault/prod.txt",
        "{root}/.sdd/worktrees/other/src/vault/prod.txt",
        "{root}/.sdd/workspaces/other/src/vault/prod.txt",
        "{worktree}/.claude/worktrees/x/src/vault/.sdd/worktrees/y/prod.txt",
    ],
    ids=["claude", "sibling", "workspace", "made-up-inside"],
)
def test_deny_holds_inside_another_checkout(tmp_path: Path, target: str) -> None:
    root, worktree = _project(tmp_path, RULES)
    hooks = _hooks_after_spawn(worktree)

    refused, message = _call(hooks, worktree, "Write", file_path=target.format(root=root, worktree=worktree))

    assert refused
    assert "deny-vault" in message


def test_deny_holds_through_a_symlink_into_a_nested_checkout(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)
    vault = worktree / ".claude" / "worktrees" / "x" / "src" / "vault"
    vault.mkdir(parents=True)
    (worktree / "shortcut").symlink_to(vault)

    assert _call(_hooks_after_spawn(worktree), worktree, "Write", file_path="shortcut/prod.txt")[0]


def test_an_allow_rule_is_not_widened_by_a_nested_checkout(tmp_path: Path) -> None:
    rules = [PermissionRule(id="allow-src", action=RuleAction.ALLOW, tool="Write", path="src/*")]
    nested = tmp_path / ".claude" / "worktrees" / "x" / "src" / "a.txt"

    assert not match_tool_call(rules, "Write", {"file_path": str(nested)}, trees=(tmp_path,)).matched


def test_path_policy_ignores_a_directory_that_only_looks_like_a_checkout(tmp_path: Path) -> None:
    _root, worktree = _project(tmp_path, RULES)
    write_policy(worktree, SESSION, policy_from_task_fields(SESSION, owned_files=["src/ok*"], evidence_producers=[]))
    target = worktree / ".claude" / "worktrees" / "made-up" / "src" / "ok.txt"

    assert _call(_hooks_after_spawn(worktree), worktree, "Write", file_path=str(target))[0]


@pytest.mark.parametrize(
    "command",
    [
        "cd sub && git push origin x --force",
        "git commit -m m; git push --force",
        "false || git push --force",
        "echo y | git push --force",
        "sleep 1 & git push --force",
        "cd sub\ngit push --force",
    ],
)
def test_deny_covers_each_chained_command(tmp_path: Path, command: str) -> None:
    _root, worktree = _project(tmp_path, RULES)

    refused, message = _call(_hooks_after_spawn(worktree), worktree, "Bash", command=command)

    assert refused
    assert "deny-force-push" in message


@pytest.mark.parametrize(
    ("command", "covered"),
    [
        ("git status", True),
        ("git status -s && git status 2>&1", True),
        ("git status && rm -r build", False),
        ('git status "a; rm -r build"', False),
    ],
)
def test_allow_needs_every_chained_command(tmp_path: Path, command: str, covered: bool) -> None:
    rules = [PermissionRule(id="allow-status", action=RuleAction.ALLOW, tool="Bash", command="git status*")]

    assert match_tool_call(rules, "Bash", {"command": command}, trees=(tmp_path,)).matched is covered


def test_double_star_in_a_deny_command_crosses_slashes(tmp_path: Path) -> None:
    rules = [PermissionRule(id="deny-push", action=RuleAction.DENY, tool="Bash", command="git push **--force*")]

    assert match_tool_call(rules, "Bash", {"command": "git push a/b --force x/y"}, trees=(tmp_path,)).matched


@pytest.mark.parametrize("command", ["cat .env", "cat a/b/.env"])
def test_double_star_slash_in_a_deny_command_also_matches_no_directory(tmp_path: Path, command: str) -> None:
    rules = [PermissionRule(id="deny-env", action=RuleAction.DENY, tool="Bash", command="cat **/.env*")]

    assert match_tool_call(rules, "Bash", {"command": command}, trees=(tmp_path,)).matched


@pytest.mark.parametrize(
    ("pattern", "command"),
    [
        ("git push *--force*", "cd sub && git push origin x \\\n--force"),
        ("git commit *--no-verify*", 'git add -A && git commit -m "a; b" --no-verify'),
        ("git push *--force*", "true # note \\\ngit push origin x --force"),
    ],
    ids=["continuation", "quoted-separator", "comment-then-command"],
)
def test_deny_is_not_hidden_by_how_a_line_is_cut(tmp_path: Path, pattern: str, command: str) -> None:
    rules = [PermissionRule(id="deny-it", action=RuleAction.DENY, tool="Bash", command=pattern)]

    assert match_tool_call(rules, "Bash", {"command": command}, trees=(tmp_path,)).matched


@pytest.mark.parametrize(
    ("command", "covered"),
    [
        ("git status \\\n-s", True),
        ("git status &<f rm -r build", False),
        ("git status # note \\\nrm -r build", False),
        ("git status a\\\\\nrm -r build", False),
    ],
    ids=["continuation", "ampersand-input", "comment", "literal-backslash"],
)
def test_allow_is_not_widened_by_line_joining(tmp_path: Path, command: str, covered: bool) -> None:
    rules = [PermissionRule(id="allow-status", action=RuleAction.ALLOW, tool="Bash", command="git status*")]

    assert match_tool_call(rules, "Bash", {"command": command}, trees=(tmp_path,)).matched is covered


def test_powershell_allow_does_not_join_lines_at_a_trailing_backslash(tmp_path: Path) -> None:
    rules = [PermissionRule(id="allow-list", action=RuleAction.ALLOW, tool="PowerShell", command="Get-ChildItem *")]
    command = "Get-ChildItem C:\\src\\\nRemove-Item -Recurse C:\\build"

    assert not match_tool_call(rules, "PowerShell", {"command": command}, trees=(tmp_path,)).matched
