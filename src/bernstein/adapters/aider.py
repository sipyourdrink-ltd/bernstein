"""Aider CLI adapter."""

from __future__ import annotations

import subprocess
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.models import ModelConfig

from bernstein.adapters.base import DEFAULT_TIMEOUT_SECONDS, CLIAdapter, SpawnResult, build_worker_cmd
from bernstein.adapters.env_isolation import build_filtered_env

# Map Bernstein short model names to aider model identifiers.
# Aider accepts provider-prefixed names (e.g. "openai/gpt-5.5", "anthropic/claude-opus-4-7").
# Short names are mapped to the most common aider-compatible IDs; unknown names pass through.
# Last verified against upstream aider-chat 0.86.2 on 2026-08-10 - install: `pip install aider-chat`.
_MODEL_MAP: dict[str, str] = {
    "opus": "anthropic/claude-opus-4-7",
    "opus-4-6": "anthropic/claude-opus-4-6",  # pinned fallback
    "sonnet": "anthropic/claude-sonnet-4-6",
    "haiku": "anthropic/claude-haiku-4-5-20251001",
    "gpt-5.5": "openai/gpt-5.5",
    "gpt-5.5-mini": "openai/gpt-5.5-mini",
    "gpt-5.4": "openai/gpt-5.4",  # pinned fallback
    "gpt-5.4-mini": "openai/gpt-5.4-mini",
}


def _declared_files(workdir: Path, declared: list[str]) -> list[str]:
    """Entries of *declared* that name an existing file inside *workdir*, outside ``.git``.

    Globs, anchored paths, ``..`` parts, option-like names, unprintable
    characters and hard-linked files are left out. So is a missing file: aider
    would create it empty even when the model writes nothing. The file can
    change before aider opens it: this is a filter for mistakes in a task, not
    a security boundary.
    """
    root = workdir.resolve()
    files: list[str] = []
    for name in dict.fromkeys(declared):
        posix, windows = PurePosixPath(name), PureWindowsPath(name)
        if (
            not name.isprintable()
            or name.startswith("-")
            or name.endswith(("/", "/."))
            or any(c in name for c in "*?[")
            or posix.anchor
            or windows.anchor
            or ".." in windows.parts  # splits on both separators
        ):
            continue
        try:
            # Check the spelling Aider will open. Python 3.12 can resolve a
            # symlink containing "file/.." even when that path cannot be opened.
            candidate = root / name
            links = candidate.stat().st_nlink
            target = candidate.resolve(strict=True)
        except (OSError, RuntimeError):  # missing, too long, a symlink loop or a link that leads nowhere
            continue
        # Lower-cased: the filesystem may be case-insensitive.
        # A second hard link may sit outside the worktree or inside ``.git``.
        if (
            target.is_file()
            and links <= 1
            and target.is_relative_to(root)
            and ".git" not in (part.lower() for part in target.relative_to(root).parts)
        ):
            files.append(name)
    return files


class AiderAdapter(CLIAdapter):
    """Spawn and monitor Aider CLI sessions.

    Aider runs in non-interactive mode via ``--message``, auto-confirms prompts
    with ``--yes-always``, and commits changes automatically. In a Bernstein
    worktree those commits stay isolated until the orchestrator merges the
    branch.
    """

    def spawn(
        self,
        *,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        task_scope: str = "medium",
        budget_multiplier: float = 1.0,
        system_addendum: str = "",
        multimodal_context: Any | None = None,
        owned_files: list[str] | None = None,
    ) -> SpawnResult:
        self.refuse_multimodal_if_needed(multimodal_context)
        self.enforce_network_policy()
        log_path = workdir / ".sdd" / "runtime" / f"{session_id}.log"
        analytics_log_path = workdir / ".sdd" / "runtime" / f"analytics_{session_id}.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        model_id = _MODEL_MAP.get(model_config.model, model_config.model)

        cmd = [
            "aider",
            "--model",
            model_id,
            "--message",
            prompt,
            "--yes-always",  # auto-confirm all prompts (upstream renamed from --yes)
            "--auto-commits",  # explicit: create a commit per change for clean worktree history
            "--map-tokens",
            "2048",  # larger repo map for better codebase navigation
            "--no-auto-lint",  # lint is orchestrator's job, not each agent's
            "--analytics-log",
            str(analytics_log_path),
        ]
        # --file makes a declared file editable without a confirmation.
        for name in _declared_files(workdir, owned_files or []):
            cmd.extend(["--file", name])

        # Wrap with bernstein-worker for process visibility
        pid_dir = workdir / ".sdd" / "runtime" / "pids"
        wrapped_cmd = build_worker_cmd(
            cmd,
            role=session_id.rsplit("-", 1)[0],
            session_id=session_id,
            pid_dir=pid_dir,
            workdir=workdir,
            log_path=log_path,
            model=model_id,
        )

        # Aider supports both Anthropic and OpenAI models; include both API keys
        env = build_filtered_env(["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AZURE_OPENAI_API_KEY"])
        with log_path.open("w") as log_file:
            try:
                proc = subprocess.Popen(
                    wrapped_cmd,
                    cwd=workdir,
                    env=env,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except FileNotFoundError as exc:
                raise RuntimeError("aider not found in PATH. Install it with: pip install aider-chat") from exc
            except PermissionError as exc:
                raise RuntimeError(f"Permission denied executing aider: {exc}") from exc

        # Thread the live Popen handle through SpawnResult so callers
        # holding the result can call ``proc.wait()`` / ``proc.poll()``
        # to distinguish a live agent from an unreaped zombie.  The base
        # ``is_alive(pid)`` falls back to a /proc-style probe and cannot
        # tell the difference, but the orchestrator's reap path consumes
        # ``result.proc`` directly when present.  Codex/gemini/claude
        # already threaded ``proc`` through; this aligns aider/ollama.
        result = SpawnResult(pid=proc.pid, log_path=log_path, proc=proc)
        if timeout_seconds > 0:
            result.timeout_timer = self._start_timeout_watchdog(proc.pid, timeout_seconds, session_id)
        return result

    def name(self) -> str:
        return "Aider"
