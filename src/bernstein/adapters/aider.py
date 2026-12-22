"""Aider CLI adapter."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from bernstein.core.models import ModelConfig

from bernstein.adapters.base import DEFAULT_TIMEOUT_SECONDS, CLIAdapter, SpawnResult, build_worker_cmd
from bernstein.adapters.env_isolation import build_filtered_env
from bernstein.core.security.hook_gate import path_within_allowlist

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


def _gateway_url(env: Mapping[str, str]) -> str:
    """The OpenAI-compatible base URL aider is given, ``""`` when none is set."""
    return env.get("OPENAI_API_BASE", "").strip() or env.get("OPENAI_BASE_URL", "").strip()


def _declared_scope(workdir: Path, declared: list[str]) -> list[tuple[str, str]]:
    """Return ``(worktree-relative path, kind)`` for each declared entry.

    The kind is ``file``, ``dir`` or ``glob``. Only a file is opened: aider
    exits when one of several ``--file`` values is a directory, and creates a
    file literally named ``**``. A name that exists on disk is literal even when
    it contains ``*``, ``?`` or ``[``.

    Symlinks are followed, as aider does before it consults the ignore file. A
    path that resolves outside the worktree is dropped, so aider never reads a
    file that the run record lists as refused.
    """
    root = os.path.realpath(workdir)
    scope: dict[tuple[str, str], None] = {}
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
        if os.path.isdir(resolved):
            kind = "dir"
        elif os.path.isfile(resolved):
            kind = "file"
        elif re.search(r"[*?[]", rel):
            kind = "glob"
            rel += "/" if path.endswith("/") else ""
        else:
            kind = "dir" if path.endswith("/") else "file"
        scope[(rel, kind)] = None
    return list(scope)


def _literal_pattern(rel: str) -> str:
    """A gitignore pattern that matches exactly the path *rel*."""
    return "/" + re.sub(r"([\[\]!#\\*?])", r"\\\1", rel)


def _allow_patterns(rel: str, kind: str) -> list[str]:
    """The gitignore patterns that admit one declared entry."""
    if kind == "dir":
        return ["/**" if rel == "." else f"{_literal_pattern(rel)}/"]
    if kind == "file":
        return [_literal_pattern(rel)]
    pattern = "/" + rel.replace("\\", "\\\\")
    # ``app/[id]/page.tsx`` may also name a file that does not exist yet.
    if "*" in rel or "?" in rel:
        return [pattern]
    return [pattern, _literal_pattern(rel)]


def _is_owned(workdir: Path, rel: str, owned: list[tuple[str, str]]) -> bool:
    """Whether the task's declared write scope covers the file *rel*.

    Globs are matched by the same function that enforces ``owned_files`` on
    agent writes.
    """
    for entry, kind in owned:
        if rel == entry or (kind == "dir" and (entry == "." or rel.startswith(f"{entry}/"))):
            return True
        if kind == "glob" and path_within_allowlist(rel, workdir=workdir, allowlist=[entry]):
            return True
    return False


def _repo_ignore_rules(workdir: Path) -> list[str]:
    """The excluding lines of the repository's own ``.aiderignore``.

    ``!`` lines are left out. Appended after the task's allow list they could
    re-open paths outside the declared set.
    """
    path = workdir / ".aiderignore"
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    return [line for line in lines if line.strip() and not line.lstrip().startswith(("!", "#"))]


def _repo_excluded(rules: list[str], paths: list[str]) -> set[str]:
    """Return the *paths* that the repository's ignore *rules* exclude.

    Aider does not apply the ignore file to ``--read``, so those paths are
    checked here. ``git check-ignore`` in an empty scratch repository applies
    the rules and nothing else.
    """
    if not rules or not paths:
        return set()
    env = build_filtered_env()
    with tempfile.TemporaryDirectory() as scratch:
        git = ["git", "-C", scratch, "-c", f"core.excludesFile={os.devnull}", "-c", "core.ignoreCase=false"]
        subprocess.run([*git, "init", "-q"], env=env, check=True, capture_output=True)
        exclude = Path(scratch, ".git", "info", "exclude")
        exclude.parent.mkdir(exist_ok=True)
        # Also without leading blanks, which some gitignore matchers drop.
        text = "".join(f"{line}\n" for rule in rules for line in (rule, rule.lstrip()))
        exclude.write_text(text, encoding="utf-8", errors="surrogateescape")
        result = subprocess.run(
            [*git, "check-ignore", "--no-index", "-z", "--stdin"],
            env=env,
            input=b"".join(os.fsencode(path) + b"\0" for path in paths),
            capture_output=True,
            check=False,
        )
    if result.returncode not in (0, 1):  # 1: nothing is excluded
        raise RuntimeError(f"cannot apply .aiderignore: {result.stderr.decode(errors='replace')}")
    return {os.fsdecode(path) for path in result.stdout.split(b"\0") if path}


class AiderAdapter(CLIAdapter):
    """Spawn and monitor Aider CLI sessions.

    Aider runs in non-interactive mode via ``--message``, auto-confirms prompts
    with ``--yes-always``, and commits changes automatically. In a Bernstein
    worktree those commits stay isolated until the orchestrator merges the
    branch.
    """

    def forwarded_endpoint(self) -> str:
        return _gateway_url(os.environ)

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

        # One URL under both names: aider and litellm cannot then prefer a
        # different one than the URL the admission policy judged.
        gateway = _gateway_url(env)
        env.pop("OPENAI_API_BASE", None)
        env.pop("OPENAI_BASE_URL", None)
        if gateway:
            env["OPENAI_API_BASE"] = env["OPENAI_BASE_URL"] = gateway

        model_id = _MODEL_MAP.get(model_config.model, model_config.model)
        # litellm rejects a bare model name ("LLM Provider NOT provided"); with an
        # OpenAI-compatible base configured, a bare name is a gateway route.
        if "/" not in model_id and gateway:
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
            "--analytics-log",
            str(analytics_log_path),
        ]

        # Explicit files keep aider from repo-mapping the whole tree: owned files
        # go in editable (aider creates missing ones), context files read-only.
        owned = _declared_scope(workdir, owned_files or [])
        context = [
            rel
            for rel, kind in _declared_scope(workdir, context_files or [])
            if kind == "file" and (workdir / rel).is_file()
        ]
        editable = [rel for rel, kind in owned if kind == "file"]
        editable += [rel for rel in context if rel not in editable and _is_owned(workdir, rel, owned)]
        read_only = [rel for rel in context if rel not in editable]
        repo_rules = _repo_ignore_rules(workdir)
        excluded = _repo_excluded(repo_rules, editable + read_only)
        for flag, paths in (("--file", editable), ("--read", read_only)):
            for rel in paths:
                if rel not in excluded:
                    cmd.extend([flag, str(workdir / rel)])
        if owned_files:
            # Task prompts carry server URLs; aider would try to scrape them.
            cmd.append("--no-detect-urls")
            # --yes-always also approves aider's "add mentioned file?" prompt, and the
            # task prompt names many paths; a whitelist ignore file keeps every path
            # outside the declared set out of the chat and the repo map. The
            # repository's exclusions come last, so they win over the allow list.
            allowed = [pattern for rel, kind in owned for pattern in _allow_patterns(rel, kind)]
            allowed += [_literal_pattern(rel) for rel in editable + read_only]
            lines = ["*", *(f"!{pattern}" for pattern in dict.fromkeys(allowed)), *repo_rules]
            ignore_path = log_path.parent / f"{session_id}.aiderignore"
            text = "".join(f"{line}\n" for line in lines)
            ignore_path.write_text(text, encoding="utf-8", errors="surrogateescape")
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
