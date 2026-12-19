# Detached task server lifecycle

Local launches enable `BERNSTEIN_SERVER_ORPHAN_WATCHDOG=1` in the server
process. The server outlives the launching CLI and checks the orchestrator
in `.sdd/runtime/spawner.pid` after a 120-second startup grace period.
It then polls every 30 seconds. Three consecutive `gone` results request
graceful Uvicorn shutdown, which flushes buffered tasks and closes the
access log. A live process or an unreadable, incomplete or missing pidfile
resets the count. This allows a long initial sync and spawner restarts.

The recovery watchdog can restart both processes after an ordinary crash.
When the spawner has stopped deliberately or exhausted its restart budget,
the watchdog leaves a stopped local server down until a live spawner appears.
Cluster servers can serve remote workers independently and stay exempt
from local orphan shutdown, including after recovery.
