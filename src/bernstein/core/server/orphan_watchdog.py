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

from bernstein.core.orchestration.process_utils import LIVENESS_GONE, classify_pidfile_liveness

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

logger = logging.getLogger(__name__)

ENV_FLAG = "BERNSTEIN_SERVER_ORPHAN_WATCHDOG"
STARTUP_GRACE_S = 120.0  # the orchestrator is started after the server
CHECK_INTERVAL_S = 30.0
MISSES_BEFORE_EXIT = 3  # Three polls span 60 s and tolerate a recovery restart.


def cluster_enabled_in_env(env: Mapping[str, str]) -> bool:
    return env.get("BERNSTEIN_CLUSTER_ENABLED", "").lower() in ("1", "true", "yes")


def configure_orphan_watchdog(env: dict[str, str]) -> None:
    """Cluster servers serve remote workers even when the local spawner exits."""
    if cluster_enabled_in_env(env):
        env.pop(ENV_FLAG, None)
    else:
        env[ENV_FLAG] = "1"


def watchdog_enabled() -> bool:
    """Return True when the launcher opted this server into the watchdog."""
    return os.environ.get(ENV_FLAG) == "1"


def owner_gone(spawner_pid_path: Path) -> bool:
    """An absent or incomplete pidfile is normal during a long bootstrap."""
    try:
        liveness, _ = classify_pidfile_liveness(spawner_pid_path)
    except OverflowError:
        # A damaged numeric pid may not fit the OS process API.
        return False
    return liveness == LIVENESS_GONE


def _terminate_self() -> None:
    # Deliver to uvicorn's handler so lifespan shutdown flushes the task store.
    # os.kill(..., SIGTERM) on Windows terminates the process immediately.
    signal.raise_signal(signal.SIGTERM)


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
        # The process probe can block on ps. Keep the ASGI event loop responsive.
        misses = misses + 1 if await asyncio.to_thread(owner_gone, spawner_pid_path) else 0
        if misses >= misses_before_exit:
            logger.warning(
                "orchestrator gone for %d checks (%s); shutting down orphaned server", misses, spawner_pid_path
            )
            (on_orphaned or _terminate_self)()
            return
        await asyncio.sleep(interval_s)
