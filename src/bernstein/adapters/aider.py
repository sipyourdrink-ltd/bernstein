"""Aider CLI adapter."""

from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bernstein.core.models import ModelConfig

from bernstein.adapters.base import DEFAULT_TIMEOUT_SECONDS, CLIAdapter, SpawnResult, build_worker_cmd
from bernstein.adapters.env_isolation import build_filtered_env

logger = logging.getLogger(__name__)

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


def _declared_scope(workdir: Path, declared: list[str]) -> dict[str, str | None]:
    """Map each declared path to its ignore-file pattern and the file it names.

    The key is a gitignore pattern for the whole declaration. The value is the
    worktree-relative file to open, or ``None`` for a directory or a glob: aider
    exits when one of several ``--file`` values is a directory, and creates a
    file literally named ``**``.

    Symlinks are followed, as aider does before it consults the ignore file. A
    path that resolves outside the worktree is dropped, so aider never reads a
    file that the run record lists as refused.
    """
    root = os.path.realpath(workdir)
    scope: dict[str, str | None] = {}
    for path in declared:
        try:
            resolved = os.path.realpath(os.path.join(root, path))
        except ValueError:  # embedded NUL byte
            resolved = ""
        inside = resolved == root or resolved.startswith(os.path.join(root, ""))
        if not inside or len(path.splitlines()) != 1:
            logger.warning("Not passing %r to aider: not a path inside the worktree", path)
            continue
        rel = Path(resolved).relative_to(root).as_posix()
        is_dir = path.endswith("/") or os.path.isdir(resolved)
        is_glob = not is_dir and not os.path.isfile(resolved) and re.search(r"[*?]", rel) is not None
        pattern = "/" + re.sub(r"([\[\]!#\\])" if is_glob else r"([\[\]!#\\*?])", r"\\\1", rel)
        if is_dir:
            pattern = "/**" if rel == "." else f"{pattern}/"
        scope[pattern] = None if is_dir or is_glob else rel
    return scope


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
        context_files: list[str] | None = None,
        owned_files: list[str] | None = None,
    ) -> SpawnResult:
        self.refuse_multimodal_if_needed(multimodal_context)
        self.enforce_network_policy()
        log_path = workdir / ".sdd" / "runtime" / f"{session_id}.log"
        analytics_log_path = workdir / ".sdd" / "runtime" / f"analytics_{session_id}.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        # Aider supports both Anthropic and OpenAI models; include both API keys
        # and custom base URL overrides so gateway-routed models reach the gateway.
        env = build_filtered_env(
            [
                "ANTHROPIC_API_KEY",
                "OPENAI_API_KEY",
                "AZURE_OPENAI_API_KEY",
                "OPENAI_API_BASE",
                "OPENAI_BASE_URL",
            ]
        )

        model_id = _MODEL_MAP.get(model_config.model, model_config.model)
        # litellm rejects a bare model name ("LLM Provider NOT provided"); with an
        # OpenAI-compatible base configured, a bare name is a gateway route.
        if "/" not in model_id and (env.get("OPENAI_API_BASE") or env.get("OPENAI_BASE_URL")):
            model_id = f"openai/{model_id}"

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
            "--no-detect-urls",  # task prompts carry server URLs; aider would try to scrape them
            "--analytics-log",
            str(analytics_log_path),
        ]

        # Explicit files keep aider from repo-mapping the whole tree: owned files
        # go in editable (aider creates missing ones), context files read-only.
        owned = _declared_scope(workdir, owned_files or [])
        context = {
            pattern: path
            for pattern, path in _declared_scope(workdir, context_files or []).items()
            if path and pattern not in owned and (workdir / path).is_file()
        }
        for path in filter(None, owned.values()):
            cmd.extend(["--file", str(workdir / path)])
        for path in context.values():
            cmd.extend(["--read", str(workdir / path)])
        if owned_files:
            # --yes-always also approves aider's "add mentioned file?" prompt, and the
            # task prompt names many paths; a whitelist ignore file keeps every path
            # outside the declared set out of the chat and the repo map.
            ignore_path = log_path.parent / f"{session_id}.aiderignore"
            ignore_path.write_text("*\n" + "".join(f"!{p}\n" for p in (*owned, *context)), encoding="utf-8")
            cmd.extend(["--aiderignore", str(ignore_path)])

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
