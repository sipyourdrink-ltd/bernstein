"""An agent's signal commands must read the files the orchestrator writes.

Signals are written under the run's checkout, while an agent usually works in a
worktree of its own. Each test takes the ``cat`` commands an agent is given and
resolves them from that agent's working directory.
"""

from __future__ import annotations

import hashlib
import shlex
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from bernstein.core.agent_signals import AgentSignalManager

from bernstein.adapters.skills_injector import inject_skills
from bernstein.core.agents import spawn_prompt, spawner_core
from bernstein.core.git.worktree_claude_md import claude_md_origin, write_claude_md

if TYPE_CHECKING:
    from collections.abc import Callable
    from unittest.mock import MagicMock

    from bernstein.core.models import Task

_TEMPLATES = Path(__file__).resolve().parents[2] / "templates"


def _signal_paths(text: str) -> dict[str, str]:
    """Map signal name to the path argument of its ``cat`` command."""
    paths: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("cat ") and line.endswith(" 2>/dev/null"):
            path = shlex.split(line.removesuffix(" 2>/dev/null"))[1]
            paths[path.rsplit("/", 1)[1]] = path
    return paths


def _write_shutdown(root: Path, session_id: str) -> None:
    AgentSignalManager(root).write_shutdown(session_id, reason="stalled", task_title="Task")


def _root_and_worktree(tmp_path: Path, session_id: str) -> tuple[Path, Path]:
    root = tmp_path / "my project"
    worktree = root / ".sdd" / "worktrees" / session_id
    worktree.mkdir(parents=True)
    return root, worktree


@pytest.mark.parametrize("module", (spawner_core, spawn_prompt))
@pytest.mark.parametrize("in_worktree", (True, False))
def test_prompt_commands_read_written_signals(
    module: object, in_worktree: bool, tmp_path: Path, make_task: Callable[..., Task]
) -> None:
    root, worktree = _root_and_worktree(tmp_path, "s-1")
    cwd = worktree if in_worktree else root

    prompt = module._render_prompt([make_task()], tmp_path / "roles", root, session_id="s-1")  # type: ignore[attr-defined]
    _write_shutdown(root, "s-1")

    assert "# SHUTDOWN" in (cwd / _signal_paths(prompt)["SHUTDOWN"]).read_text(encoding="utf-8")


def test_prompt_stays_relative_without_host_filesystem(tmp_path: Path, make_task: Callable[..., Task]) -> None:
    prompt, _ = spawner_core._render_prompt_with_receipt(
        [make_task()], tmp_path / "roles", tmp_path, session_id="s-1", agent_sees_host_paths=False
    )

    assert _signal_paths(prompt)["SHUTDOWN"] == ".sdd/runtime/signals/s-1/SHUTDOWN"


def test_skill_commands_read_written_signals_without_host_path(tmp_path: Path) -> None:
    root, worktree = _root_and_worktree(tmp_path, "s-1")

    inject_skills(
        workdir=worktree,
        role="backend",
        tasks=[],
        session_id="s-1",
        templates_dir=_TEMPLATES / "roles",
        signals_workdir=root,
    )
    skill = (worktree / ".claude" / "skills" / "bernstein-signal-check.md").read_text(encoding="utf-8")
    _write_shutdown(root, "s-1")

    assert "# SHUTDOWN" in (worktree / _signal_paths(skill)["SHUTDOWN"]).read_text(encoding="utf-8")
    assert tmp_path.name not in skill


@pytest.mark.parametrize("module", (spawner_core, spawn_prompt))
def test_instructions_act_on_content_not_on_existence(
    module: object, tmp_path: Path, make_task: Callable[..., Task]
) -> None:
    """A signal withdrawn from a sandbox is an empty file, which must not stop the agent."""
    root, worktree = _root_and_worktree(tmp_path, "s-1")
    prompt = module._render_prompt([make_task()], tmp_path / "roles", root, session_id="s-1")  # type: ignore[attr-defined]
    inject_skills(workdir=worktree, role="backend", tasks=[], session_id="s-1", templates_dir=_TEMPLATES / "roles")
    skill = (worktree / ".claude" / "skills" / "bernstein-signal-check.md").read_text(encoding="utf-8")

    for text in (prompt, skill):
        assert "An empty or missing file means no signal." in text
        for name in ("SHUTDOWN", "WAKEUP"):
            assert f"If **{name}** has content" in text
            assert f"**{name}** exists" not in text


def test_seeded_signal_template_acts_on_content() -> None:
    text = (_TEMPLATES / "prompts" / "signal-check.md").read_text(encoding="utf-8")
    assert "An empty or missing file means no signal." in text
    assert "## If SHUTDOWN has content" in text
    assert "## If WAKEUP has content" in text


def test_spawned_worktree_agent_is_pointed_at_the_run_checkout(
    tmp_path: Path, make_task: Callable[..., Task], mock_adapter_factory: Callable[..., MagicMock]
) -> None:
    from bernstein.core.spawner import AgentSpawner

    adapter = mock_adapter_factory(pid=42)
    templates_dir = tmp_path / "templates" / "roles"
    templates_dir.mkdir(parents=True)
    worktree = tmp_path / ".sdd" / "worktrees" / "agent"
    worktree.mkdir(parents=True)
    spawner = AgentSpawner(adapter, templates_dir, tmp_path, use_worktrees=True, default_model="mock-model")

    with patch.object(spawner._worktree_mgr, "create", return_value=worktree):
        session = spawner.spawn_for_tasks([make_task()])
    _write_shutdown(tmp_path, session.id)

    path = _signal_paths(adapter.spawn.call_args.kwargs["prompt"])["SHUTDOWN"]
    assert "# SHUTDOWN" in (worktree / path).read_text(encoding="utf-8")


@pytest.mark.parametrize("linked", (False, True))
def test_resumed_agent_instructions_name_its_own_session_and_tasks(
    linked: bool, tmp_path: Path, make_task: Callable[..., Task], mock_adapter_factory: Callable[..., MagicMock]
) -> None:
    root, worktree = _root_and_worktree(tmp_path, "s-old")
    inject_skills(
        workdir=worktree,
        role="backend",
        tasks=[make_task(id="T-first")],
        session_id="s-old",
        templates_dir=_TEMPLATES / "roles",
        signals_workdir=root,
    )
    skill = worktree / ".claude" / "skills" / "bernstein-signal-check.md"
    completion = skill.with_name("bernstein-completion-protocol.md")
    outside = tmp_path / "outside.md"
    if linked:
        outside.write_text("untouched", encoding="utf-8")
        # The first file rewritten, so the second shows a refusal stops nothing.
        completion.unlink()
        completion.symlink_to(outside)
    claude_md = write_claude_md(
        worktree,
        [make_task(id="T-first")],
        session_id="s-old",
        role="backend",
        workdir=root,
        context_files=["docs/brief.md"],
    )
    if linked:
        claude_md.write_bytes(claude_md.read_bytes() + b"Keep my note.\n")
    written_first = claude_md.read_bytes()
    repair = make_task(id="T-repair")
    repair.metadata["context_files"] = ["docs/brief.md"]
    _write_shutdown(root, "s-old")
    adapter = mock_adapter_factory()
    adapter.name.return_value = "resume-fixture"
    spawner = spawner_core.AgentSpawner(adapter, _TEMPLATES / "roles", root, default_model="mock-model")

    session = spawner.spawn_for_resume([repair], worktree_path=worktree, changed_files=[])

    shutdown = worktree / _signal_paths(skill.read_text(encoding="utf-8"))["SHUTDOWN"]
    assert shutdown.resolve().parent.name == session.id
    assert not shutdown.exists()
    assert (root / ".sdd" / "runtime" / "signals" / "s-old" / "SHUTDOWN").is_file()
    digests = {r["template_name"]: r["rendered_digest"] for r in session.injected_skills}
    assert digests[skill.name] == hashlib.blake2b(skill.read_bytes()).hexdigest()
    if linked:
        assert outside.read_text(encoding="utf-8") == "untouched"
        assert claude_md.read_bytes() == written_first
        return
    instructions = claude_md.read_text(encoding="utf-8")
    assert claude_md_origin(claude_md) == "generated"
    assert f"`agent/{session.id}`" in instructions
    assert "(id=T-repair)" in instructions
    assert "- `docs/brief.md`" in instructions
    assert "s-old" not in instructions and "T-first" not in instructions
    text = completion.read_text(encoding="utf-8")
    assert "bernstein task complete T-repair " in text
    assert "T-first" not in text
    assert digests[completion.name] == hashlib.blake2b(completion.read_bytes()).hexdigest()
