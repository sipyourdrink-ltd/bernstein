"""Atlassian Rovo CLI adapter, with a Rovo Dev CLI (``acli rovodev``) fallback.

Rovo CLI (``rovo``) replaces Rovo Dev CLI, which runs as the ``rovodev``
subcommand of the Atlassian CLI (``acli``) and reaches end of life in early
2027. Both take the same ``run`` options, so only the command prefix differs:

* ``rovo run --yolo <prompt>``
* ``acli rovodev run --yolo <prompt>``

:func:`resolve_rovo_command` picks the prefix at spawn time: ``rovo`` when it
is on ``PATH``, ``acli rovodev`` when only ``acli`` is, and ``rovo`` when
neither is, so the worker's "command not found" error names the CLI to
install.

See: https://community.atlassian.com/forums/discussion/3315222/introducing-rovo-cli-beta
"""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.models import ModelConfig

from bernstein.adapters.base import DEFAULT_TIMEOUT_SECONDS, CLIAdapter, SpawnResult, build_worker_cmd
from bernstein.adapters.env_isolation import build_filtered_env

#: Rovo CLI binary.
ROVO_BINARY: str = "rovo"

#: Atlassian CLI binary, which runs Rovo Dev CLI as ``acli rovodev``.
ACLI_BINARY: str = "acli"


def resolve_rovo_command() -> list[str]:
    """Return the argv prefix that starts a non-interactive Rovo run.

    Returns:
        ``["rovo", "run"]`` when ``rovo`` is on ``PATH``, or when neither
        ``rovo`` nor ``acli`` is. ``["acli", "rovodev", "run"]`` when only
        ``acli`` is on ``PATH``.
    """
    if shutil.which(ROVO_BINARY) is None and shutil.which(ACLI_BINARY) is not None:
        return [ACLI_BINARY, "rovodev", "run"]
    return [ROVO_BINARY, "run"]


class RovoAdapter(CLIAdapter):
    """Spawn and monitor Atlassian Rovo CLI sessions.

    Rovo CLI is Atlassian's CLI coding agent. A prompt passed to ``run``
    executes as a single non-interactive instruction, and ``--yolo``
    auto-approves tool invocations so sessions can run unattended. Machines
    that only have Rovo Dev CLI run the same command through
    ``acli rovodev``; see :func:`resolve_rovo_command`.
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
    ) -> SpawnResult:
        """Spawn a Rovo CLI session.

        Args:
            prompt: Task prompt passed positionally to ``rovo run`` (or
                ``acli rovodev run``).
            workdir: Project working directory.
            model_config: Model and effort configuration (passed through as
                metadata only; Rovo selects its own model).
            session_id: Unique session identifier used for log/pid metadata.
            mcp_config: Unused; accepted for interface compatibility.
            timeout_seconds: Watchdog timeout for the spawned process.
            task_scope: Unused; accepted for interface compatibility.
            budget_multiplier: Unused; accepted for interface compatibility.
            system_addendum: Unused; accepted for interface compatibility.

        Returns:
            SpawnResult describing the launched worker process.

        Raises:
            RuntimeError: If the CLI is not installed or is not executable.
        """
        self.refuse_multimodal_if_needed(multimodal_context)
        log_path = workdir / ".sdd" / "runtime" / f"{session_id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        cmd = [*resolve_rovo_command(), "--yolo", prompt]

        pid_dir = workdir / ".sdd" / "runtime" / "pids"
        wrapped_cmd = build_worker_cmd(
            cmd,
            role=session_id.rsplit("-", 1)[0],
            session_id=session_id,
            pid_dir=pid_dir,
            workdir=workdir,
            log_path=log_path,
            model=model_config.model,
        )

        env = build_filtered_env(
            ["ATLASSIAN_API_TOKEN", "ACLI_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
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
                msg = (
                    f"{cmd[0]} not found in PATH. Install Rovo CLI and sign in once with: rovo login "
                    "(Rovo Dev CLI, run through acli rovodev, is used when only acli is installed)"
                )
                raise RuntimeError(msg) from exc
            except PermissionError as exc:
                raise RuntimeError(f"Permission denied executing {cmd[0]}: {exc}") from exc

        result = SpawnResult(pid=proc.pid, log_path=log_path, proc=proc)
        if timeout_seconds > 0:
            result.timeout_timer = self._start_timeout_watchdog(proc.pid, timeout_seconds, session_id)
        return result

    def name(self) -> str:
        """Return the human-readable adapter name."""
        return "Rovo Dev"
