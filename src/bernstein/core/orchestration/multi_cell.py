"""Multi-cell orchestrator: coordinates multiple cells, each with its own manager + workers.

The VP cell sits above all other cells and handles cross-cell coordination:
decomposing goals into subsystem objectives, resolving inter-cell blockers,
and rebalancing work when cells are overloaded or stuck.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx

from bernstein.core.bulletin import BulletinBoard, BulletinMessage, SignalActionFailure
from bernstein.core.models import (
    AgentSession,
    Cell,
    Complexity,
    OrchestratorConfig,
    Scope,
    Task,
    TaskStatus,
)
from bernstein.core.orchestration.orchestrator import TickResult, group_by_role
from bernstein.core.orchestration.tick_pipeline import known_task_epoch
from bernstein.core.replay.journal import EventJournal
from bernstein.core.security.audit_chain import AuditChainStore
from bernstein.core.security.run_closure import RunClosureOutcome, close_run
from bernstein.core.tasks.lifecycle import transition_agent

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.communication.signal_actions import ClearanceGateCoordinator
    from bernstein.core.spawner import AgentSpawner

logger = logging.getLogger(__name__)


@dataclass
class CellStatus:
    """Snapshot of a cell's current state.

    Args:
        cell_id: Cell identifier.
        open_tasks: Number of open tasks in this cell.
        active_agents: Number of alive agents in this cell.
        blocked_tasks: Number of blocked tasks.
        done_tasks: Number of completed tasks.
        failed_tasks: Number of failed tasks.
    """

    cell_id: str
    open_tasks: int = 0
    active_agents: int = 0
    blocked_tasks: int = 0
    done_tasks: int = 0
    failed_tasks: int = 0


@dataclass
class MultiCellTickResult:
    """Summary of one multi-cell orchestrator cycle.

    Args:
        cell_results: Per-cell tick results keyed by cell_id.
        vp_actions: Actions taken by the VP (rebalances, new cells, etc.).
        blockers_found: Number of active blockers on the bulletin board.
        errors: Any errors encountered during the tick.
    """

    cell_results: dict[str, TickResult] = field(default_factory=dict)
    vp_actions: list[str] = field(default_factory=list)
    blockers_found: int = 0
    errors: list[str] = field(default_factory=list)


def _fetch_tasks_for_cell(
    client: httpx.Client,
    base_url: str,
    status: str,
    cell_id: str,
) -> list[Task]:
    """Fetch tasks from the server filtered by status and cell_id.

    Args:
        client: httpx client.
        base_url: Server base URL.
        status: Task status filter.
        cell_id: Cell to filter tasks for.

    Returns:
        Tasks matching both status and cell_id.
    """
    resp = client.get(
        f"{base_url}/tasks",
        params={"status": status, "cell_id": cell_id},
    )
    resp.raise_for_status()
    tasks: list[Task] = [
        Task(
            id=raw["id"],
            title=raw["title"],
            description=raw["description"],
            role=raw["role"],
            priority=raw.get("priority", 2),
            scope=Scope(raw.get("scope", "medium")),
            complexity=Complexity(raw.get("complexity", "medium")),
            estimated_minutes=raw.get("estimated_minutes", 30),
            status=TaskStatus(raw.get("status", "open")),
            depends_on=raw.get("depends_on", []),
            owned_files=raw.get("owned_files", []),
            assigned_agent=raw.get("assigned_agent"),
            result_summary=raw.get("result_summary"),
            created_at=known_task_epoch(raw.get("created_at")),
            cell_id=raw.get("cell_id"),
        )
        for raw in resp.json()
    ]
    return tasks


def cell_status(cell: Cell) -> CellStatus:
    """Build a status snapshot for a cell.

    Args:
        cell: Cell to summarise.

    Returns:
        CellStatus with task and agent counts.
    """
    alive = sum(1 for w in cell.workers if w.status != "dead")
    if cell.manager and cell.manager.status != "dead":
        alive += 1

    open_count = sum(1 for t in cell.task_queue if t.status == TaskStatus.OPEN)
    blocked_count = sum(1 for t in cell.task_queue if t.status == TaskStatus.BLOCKED)
    done_count = sum(1 for t in cell.task_queue if t.status == TaskStatus.DONE)
    failed_count = sum(1 for t in cell.task_queue if t.status == TaskStatus.FAILED)

    return CellStatus(
        cell_id=cell.id,
        open_tasks=open_count,
        active_agents=alive,
        blocked_tasks=blocked_count,
        done_tasks=done_count,
        failed_tasks=failed_count,
    )


class MultiCellOrchestrator:
    """Coordinates multiple cells, each with its own manager + workers.

    The multi-cell orchestrator adds a VP layer above individual cell
    orchestrators. Each tick:
      1. VP reviews cross-cell status via the bulletin board.
      2. Each cell runs its own orchestrator tick.
      3. Bulletin board is checked for blockers.
      4. Rebalancing is triggered if any cell is overloaded/stuck.

    Args:
        config: Orchestrator configuration (shared across cells).
        spawner: Agent spawner for all cells.
        workdir: Project working directory.
        bulletin: Shared bulletin board instance.
        client: httpx client for server communication.
    """

    def __init__(
        self,
        config: OrchestratorConfig,
        spawner: AgentSpawner,
        workdir: Path,
        bulletin: BulletinBoard | None = None,
        client: httpx.Client | None = None,
        clearance_coordinator: ClearanceGateCoordinator | None = None,
    ) -> None:
        if config.hash_profile not in ("py-json-v1", "jcs-v2"):
            raise ValueError(f"unknown hash_profile {config.hash_profile!r}")
        self._config = config
        self._spawner = spawner
        if hasattr(self._spawner, "set_max_agent_runtime_s"):
            self._spawner.set_max_agent_runtime_s(config.max_agent_runtime_s)
        self._workdir = workdir
        self._bulletin = bulletin or BulletinBoard()
        self._client = client or httpx.Client(timeout=10.0)
        self._cells: dict[str, Cell] = {}
        self._running = False
        self._closure_outcome = RunClosureOutcome.COMPLETED
        self._run_id = os.environ.get("BERNSTEIN_RUN_ID") or datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        self._recorder = EventJournal.resume(
            run_id=self._run_id, sdd_dir=workdir / ".sdd", hash_profile=config.hash_profile
        )
        self._last_bulletin_ts: float = 0.0
        # Optional clearance-gate coordinator (#2556). When wired, a posted
        # ``blocker`` is not merely logged: it is deterministically projected
        # into a clearance task plus injected ``depends_on`` edges, sealed as a
        # ``signal.gate_projection`` receipt on the audit chain. When ``None``,
        # blockers stay observe-only (logged), preserving legacy behaviour.
        self._clearance_coordinator = clearance_coordinator

    @property
    def cells(self) -> dict[str, Cell]:
        """Currently tracked cells, keyed by cell_id."""
        return self._cells.copy()

    @property
    def bulletin(self) -> BulletinBoard:
        """The shared bulletin board."""
        return self._bulletin

    def register_cell(self, cell: Cell) -> None:
        """Register a cell with the multi-cell orchestrator.

        Args:
            cell: Cell to add. Overwrites if cell.id already exists.
        """
        self._cells[cell.id] = cell
        logger.info("Registered cell %s (%s)", cell.id, cell.name)

    def remove_cell(self, cell_id: str) -> Cell | None:
        """Remove a cell from tracking.

        Args:
            cell_id: ID of cell to remove.

        Returns:
            The removed Cell, or None if not found.
        """
        return self._cells.pop(cell_id, None)

    def tick(self) -> MultiCellTickResult:
        """Execute one multi-cell orchestrator cycle.

        Steps:
            1. Check bulletin board for new blockers.
            2. For each cell: run cell-level tick.
            3. Collect cross-cell status.
            4. Rebalance if needed.

        Returns:
            Summary of what happened this tick.
        """
        result = MultiCellTickResult()

        # 1. Check bulletin for blockers
        new_messages = self._bulletin.read_since(self._last_bulletin_ts)
        if new_messages:
            self._last_bulletin_ts = max(m.timestamp for m in new_messages)

        blockers = [m for m in new_messages if m.type == "blocker"]
        result.blockers_found = len(blockers)

        for blocker in blockers:
            logger.warning(
                "Blocker from %s (cell=%s): %s",
                blocker.agent_id,
                blocker.cell_id or "global",
                blocker.content,
            )
            # Materialize the blocker into an audit-anchored clearance gate when
            # a coordinator is wired: the projection creates a clearance task
            # plus injected ``depends_on`` edges so dependent work is withheld
            # until the clearance is terminal, instead of merely being logged.
            if self._clearance_coordinator is not None:
                try:
                    spec = self._clearance_coordinator.materialize(blocker)
                    if spec is not None:
                        result.vp_actions.append(
                            f"clearance gate {spec.clearance_task_id} materialized "
                            f"({len(spec.injected_edges)} edge(s), cell={blocker.cell_id or 'global'})"
                        )
                except Exception as exc:
                    logger.error("clearance gate materialization failed: %s", exc)
                    result.errors.append(f"clearance_gate: {exc}")

        # 2. For each cell: run cell-level tick
        for cell_id, cell in self._cells.items():
            try:
                cell_tick = self._tick_cell(cell)
                result.cell_results[cell_id] = cell_tick
            except Exception as exc:
                logger.error("Cell %s tick failed: %s", cell_id, exc)
                result.errors.append(f"cell_{cell_id}: {exc}")

        # 3. Collect statuses and check for rebalancing
        statuses = {cid: cell_status(c) for cid, c in self._cells.items()}
        rebalance_actions = self._check_rebalance(statuses)
        result.vp_actions.extend(rebalance_actions)

        # 4. Log summary
        self._log_summary(result)

        return result

    def _tick_cell(self, cell: Cell) -> TickResult:
        """Run one orchestrator tick scoped to a single cell.

        Fetches open tasks for this cell, groups them, spawns agents
        within the cell's capacity, and checks done tasks.

        Args:
            cell: Cell to tick.

        Returns:
            TickResult for this cell.
        """
        result = TickResult()
        base = self._config.server_url

        # Fetch open tasks for this cell
        try:
            open_tasks = _fetch_tasks_for_cell(
                self._client,
                base,
                "open",
                cell.id,
            )
        except httpx.HTTPError as exc:
            logger.error("Failed to fetch tasks for cell %s: %s", cell.id, exc)
            result.errors.append(f"fetch_open_{cell.id}: {exc}")
            return result

        result.open_tasks = len(open_tasks)

        # Group into batches with fair scheduling
        task_created_at = {task.id: task.created_at for task in open_tasks if task.created_at > 0}
        batches = group_by_role(open_tasks, self._config.max_tasks_per_agent, task_created_at=task_created_at)

        # Count alive agents in this cell
        alive_count = sum(1 for w in cell.workers if w.status != "dead")
        if cell.manager and cell.manager.status != "dead":
            alive_count += 1
        result.active_agents = alive_count

        # Spawn agents if capacity allows
        for batch in batches:
            if alive_count >= cell.max_workers + 1:  # +1 for manager
                break
            try:
                session = self._spawner.spawn_for_tasks(batch)
                session.cell_id = cell.id
                cell.workers.append(session)
                alive_count += 1
                result.spawned.append(session.id)
                logger.info(
                    "Spawned %s in cell %s for %d tasks",
                    session.id,
                    cell.id,
                    len(batch),
                )
            except Exception as exc:
                logger.error(
                    "Spawn failed in cell %s for batch %s: %s",
                    cell.id,
                    [t.id for t in batch],
                    exc,
                )
                result.errors.append(f"spawn_{cell.id}: {exc}")

        # Reap dead workers
        self._reap_dead_workers(cell, result)

        return result

    def _reap_dead_workers(self, cell: Cell, result: TickResult) -> None:
        """Remove dead workers from a cell's worker list.

        Args:
            cell: Cell to clean up.
            result: TickResult to record reaped agents into.
        """
        now = time.time()
        alive_workers: list[AgentSession] = []

        for worker in cell.workers:
            if worker.status == "dead":
                continue
            if not self._spawner.check_alive(worker):
                transition_agent(worker, "dead", actor="multi_cell", reason="process not alive")
                self._spawner.revoke_agent_token(worker.id)
                result.reaped.append(worker.id)
                logger.info("Reaped dead worker %s from cell %s", worker.id, cell.id)
                continue
            # Check heartbeat timeout
            if worker.heartbeat_ts > 0 and now - worker.heartbeat_ts > self._config.heartbeat_timeout_s:
                self._spawner.kill(worker)
                result.reaped.append(worker.id)
                logger.warning(
                    "Reaped stale worker %s from cell %s (heartbeat %.0fs ago)",
                    worker.id,
                    cell.id,
                    now - worker.heartbeat_ts,
                )
                continue
            alive_workers.append(worker)

        cell.workers = alive_workers

    def _check_rebalance(self, statuses: dict[str, CellStatus]) -> list[str]:
        """Check if any cells need rebalancing and return VP actions taken.

        Current heuristic: flag cells with >15 open tasks or >3 blockers.

        Args:
            statuses: Per-cell status snapshots.

        Returns:
            List of human-readable action descriptions.
        """
        actions: list[str] = []

        for cell_id, status in statuses.items():
            if status.open_tasks > 15:
                msg = f"Cell {cell_id} overloaded ({status.open_tasks} open tasks). Consider splitting into a new cell."
                actions.append(msg)
                self._bulletin.post(
                    BulletinMessage(
                        agent_id="vp",
                        type="alert",
                        content=msg,
                        cell_id=cell_id,
                    )
                )
                logger.warning(msg)

            if status.blocked_tasks > 3:
                msg = f"Cell {cell_id} has {status.blocked_tasks} blocked tasks. VP escalation needed."
                actions.append(msg)
                try:
                    self._bulletin.post(
                        BulletinMessage(
                            agent_id="vp",
                            type="blocker",
                            content=msg,
                            cell_id=cell_id,
                        )
                    )
                except SignalActionFailure:
                    # A board wired with a clearance-gate post hook refuses to
                    # acknowledge a blocker whose gate did not materialize. The
                    # message is queued for retry on the board; surfacing the
                    # advisory must not abort the whole tick, matching the
                    # ``clearance_coordinator=`` wiring which degrades the same
                    # failure into ``result.errors``.
                    logger.exception("clearance gate for the VP escalation blocker did not materialize")
                logger.warning(msg)

        return actions

    def _log_summary(self, result: MultiCellTickResult) -> None:
        """Write a one-line summary to the orchestrator log.

        Args:
            result: MultiCellTickResult from the current tick.
        """
        log_dir = self._workdir / ".sdd" / "runtime"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "multi_cell.log"

        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        total_spawned = sum(len(cr.spawned) for cr in result.cell_results.values())
        total_open = sum(cr.open_tasks for cr in result.cell_results.values())
        line = (
            f"[{ts}] cells={len(self._cells)} open={total_open} "
            f"spawned={total_spawned} blockers={result.blockers_found} "
            f"vp_actions={len(result.vp_actions)} errors={len(result.errors)}\n"
        )
        with log_path.open("a") as f:
            f.write(line)

    def run(self) -> None:
        """Run the multi-cell orchestrator loop until stopped.

        Blocks the calling thread.
        """
        import time as _time

        self._running = True
        self._recorder.record("run_started", run_id=self._run_id, mode="multi_cell")
        try:
            from bernstein.core.orchestration.run_closure_owner import write_spawner_run_owner

            write_spawner_run_owner(
                sdd_dir=self._workdir / ".sdd",
                run_id=self._run_id,
                journal_head=self._recorder.fingerprint(),
                journal_event_count=self._recorder.event_count(),
            )
        except OSError as exc:
            logger.warning("Run owner record not written for %s: %s", self._run_id, exc)
        logger.info(
            "MultiCellOrchestrator started (cells=%d, poll=%ds)",
            len(self._cells),
            self._config.poll_interval_s,
        )
        try:
            while self._running:
                self.tick()
                _time.sleep(self._config.poll_interval_s)
        except KeyboardInterrupt:
            self._closure_outcome = RunClosureOutcome.CANCELLED
            raise
        except Exception:
            self._closure_outcome = RunClosureOutcome.FAILED
            raise
        finally:
            self._recorder.record(
                "run_completed",
                run_id=self._run_id,
                outcome=self._closure_outcome.value,
                mode="multi_cell",
            )
            try:
                close_run(
                    chain=AuditChainStore(self._workdir / ".sdd" / "audit"),
                    run_id=self._run_id,
                    outcome=self._closure_outcome,
                    actor="multi_cell_orchestrator",
                    run_journal_head=self._recorder.fingerprint(),
                    run_journal_event_count=self._recorder.event_count(),
                )
            except Exception:
                # Failure to authenticate closure must leave the projection
                # open without hiding the execution result that preceded it.
                logger.exception("Failed to write multi-cell run closure")
            logger.info("MultiCellOrchestrator stopped")

    def stop(self, *, outcome: RunClosureOutcome | str = RunClosureOutcome.CANCELLED) -> None:
        """Signal the run loop to exit after the current tick."""
        self._closure_outcome = RunClosureOutcome(outcome)
        self._running = False
