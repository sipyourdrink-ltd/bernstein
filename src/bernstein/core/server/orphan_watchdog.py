"""Exit a detached task server once the orchestrator that owns it is gone.

``_start_server`` launches uvicorn with ``start_new_session=True`` so that it
outlives the short-lived ``bernstein run`` CLI. The long-lived owner is the
orchestrator (``spawner.pid``). When that process is killed without a clean
``bernstein stop`` (SIGKILL, a wrapper timeout, a crashed agent session) the
server used to keep running with ppid=1 forever. This watchdog makes the
server exit when the orchestrator stays gone.

Opt-in: only active when ``BERNSTEIN_SERVER_ORPHAN_WATCHDOG=1`` (set by the
launchers for local, non-cluster servers).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from typing import TYPE_CHECKING

from bernstein.core.process_utils import is_process_alive

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

logger = logging.getLogger(__name__)

ENV_FLAG = "BERNSTEIN_SERVER_ORPHAN_WATCHDOG"
STARTUP_GRACE_S = 120.0  # the orchestrator is started after the server
CHECK_INTERVAL_S = 30.0
MISSES_BEFORE_EXIT = 3  # ~90 s gone; tolerates an orchestrator restart


def watchdog_enabled() -> bool:
    """Return True when the launcher opted this server into the watchdog."""
    return os.environ.get(ENV_FLAG) == "1"


def owner_alive(spawner_pid_path: Path) -> bool:
    """Return True when the orchestrator named in *spawner_pid_path* is alive."""
    try:
        pid = int(spawner_pid_path.read_text().strip())
    except (OSError, ValueError):
        return False
    return pid > 0 and is_process_alive(pid)


def _terminate_self() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


async def orphan_watchdog_loop(
    spawner_pid_path: Path,
    *,
    startup_grace_s: float = STARTUP_GRACE_S,
    interval_s: float = CHECK_INTERVAL_S,
    misses_before_exit: int = MISSES_BEFORE_EXIT,
    on_orphaned: Callable[[], None] | None = None,
) -> None:
    """Call *on_orphaned* (default: SIGTERM self) once the owner stays dead."""
    await asyncio.sleep(startup_grace_s)
    misses = 0
    while True:
        misses = 0 if owner_alive(spawner_pid_path) else misses + 1
        if misses >= misses_before_exit:
            logger.warning(
                "orchestrator gone for %d checks (%s); shutting down orphaned server", misses, spawner_pid_path
            )
            (on_orphaned or _terminate_self)()
            return
        await asyncio.sleep(interval_s)
