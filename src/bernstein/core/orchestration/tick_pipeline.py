"""Tick pipeline helpers: task fetching, batching, and server interaction.

Pure functions and TypedDicts extracted from orchestrator.py to reduce file size
while keeping the Orchestrator class as the single entry point.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from collections import defaultdict
from contextlib import suppress
from typing import TYPE_CHECKING, Any, TypedDict, cast

from bernstein.core.backlog_parser import parse_backlog_text
from bernstein.core.context_collapse import staged_context_collapse
from bernstein.core.defaults import ORCHESTRATOR
from bernstein.core.models import Task, TaskType
from bernstein.core.orchestration.best_of_n import is_best_of_n, task_n

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

    from bernstein.core.agent_log_aggregator import AgentLogSummary
    from bernstein.core.context_collapse import CollapseResult

logger = logging.getLogger(__name__)

# Fair scheduling: age threshold in seconds after which lower-priority tasks get boosted
_PRIORITY_AGE_THRESHOLD_SECONDS = 300  # 5 minutes
_PRIORITY_BOOST_AMOUNT = 1  # Boost priority by 1 (lower value = higher priority)
_MAX_PRIORITY_AGE_BOOST = 2  # Maximum cumulative boost allowed from aging (#4675)


def _task_affinity_config(task: Task) -> dict[str, object]:
    """Return normalized affinity hints from task metadata."""
    raw_affinity = task.metadata.get("affinity")
    hints: dict[str, object] = {}
    if isinstance(raw_affinity, dict):
        typed_affinity = cast("dict[object, object]", raw_affinity)
        hints.update({str(key): value for key, value in typed_affinity.items()})
    for key in ("preferred_model", "preferred_agent", "preferred_agent_id", "same_as_task", "same_agent_as_task"):
        value = task.metadata.get(key)
        if key not in hints and value is not None:
            hints[key] = value
    return hints


def _resolve_preferred_agent(
    hints: dict[str, object],
    tasks_by_id: dict[str, Task],
    effective_affinity: dict[str, str],
) -> str | None:
    """Resolve the preferred agent from affinity hints, returning the agent name or None."""
    preferred_agent = hints.get("preferred_agent")
    if isinstance(preferred_agent, str) and preferred_agent.strip():
        return preferred_agent.strip()

    preferred_agent = hints.get("preferred_agent_id")
    if isinstance(preferred_agent, str) and preferred_agent.strip():
        return preferred_agent.strip()

    same_as_task = hints.get("same_as_task") or hints.get("same_agent_as_task")
    if not isinstance(same_as_task, str) or not same_as_task.strip():
        return None

    referenced_task = tasks_by_id.get(same_as_task)
    if referenced_task is not None and referenced_task.assigned_agent:
        return referenced_task.assigned_agent
    if same_as_task in effective_affinity:
        return effective_affinity[same_as_task]
    return None


def _apply_task_affinity_hints(tasks: list[Task], agent_affinity: dict[str, str] | None) -> dict[str, str]:
    """Resolve metadata-driven affinity hints into batching inputs."""
    effective_affinity = dict(agent_affinity or {})
    tasks_by_id = {task.id: task for task in tasks}

    for task in tasks:
        hints = _task_affinity_config(task)
        preferred_model = hints.get("preferred_model")
        if isinstance(preferred_model, str) and preferred_model.strip() and not task.model:
            task.model = preferred_model.strip()

        resolved_agent = _resolve_preferred_agent(hints, tasks_by_id, effective_affinity)
        if resolved_agent is not None:
            effective_affinity[task.id] = resolved_agent

    return effective_affinity


def _group_model_hints(tasks: list[Task]) -> set[str]:
    return {task.model.strip().lower() for task in tasks if isinstance(task.model, str) and task.model.strip()}


def _group_cli_hints(tasks: list[Task]) -> set[str]:
    return {task.cli.strip().lower() for task in tasks if isinstance(task.cli, str) and task.cli.strip()}


def _group_agent_hints(tasks: list[Task], agent_affinity: dict[str, str]) -> set[str]:
    return {
        agent_affinity[task.id].strip()
        for task in tasks
        if task.id in agent_affinity and agent_affinity[task.id].strip()
    }


def _groups_can_merge(left: list[Task], right: list[Task], agent_affinity: dict[str, str]) -> bool:
    """Return True when two groups are compatible for batching.

    Tasks with different ``dispatch_tier``, ``cli:`` or ``model:`` values must
    spawn separate agents - a single ``spawn_for_tasks`` call only consults
    the first task's routing hints, so merging would silently drop the
    second task's routing hints.
    """
    if len({task.dispatch_tier for task in left + right}) > 1:
        return False
    if len(_group_model_hints(left + right)) > 1:
        return False
    if len(_group_cli_hints(left + right)) > 1:
        return False
    return len(_group_agent_hints(left + right, agent_affinity)) <= 1


# ---------------------------------------------------------------------------
# TypedDicts shared across orchestrator sub-modules
# ---------------------------------------------------------------------------


class _RuffLocation(TypedDict, total=False):
    row: int
    column: int


class RuffViolation(TypedDict, total=False):
    """A single violation from ``ruff check --output-format=json``."""

    code: str
    filename: str
    message: str
    location: _RuffLocation


class TestResults(TypedDict, total=False):
    """Parsed pytest output with pass/fail counts and a one-line summary."""

    passed: int
    failed: int
    summary: str


class CompletionData(TypedDict, total=False):
    """Structured data extracted from an agent's runtime log after task completion."""

    files_modified: list[str]
    test_results: TestResults
    log_summary: AgentLogSummary | None


# ---------------------------------------------------------------------------
# Task server interaction helpers
# ---------------------------------------------------------------------------


def known_task_epoch(value: object) -> float:
    """Keep positive finite clocks. Zero means that elapsed time cannot be measured."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= sys.float_info.max:
        return 0.0
    return float(value)


def _task_from_dict(raw: dict[str, Any]) -> Task:
    """Keep the server's unknown creation marker instead of assigning the fetch time."""
    return Task.from_dict({**raw, "created_at": known_task_epoch(raw.get("created_at"))})


_FETCH_PAGE_SIZE = 500


def fetch_all_tasks(
    client: httpx.Client,
    base_url: str,
    statuses: list[str] | None = None,
) -> dict[str, list[Task]]:
    """Fetch all tasks from the server using paginated GET /tasks.

    Iterates through pages of ``_FETCH_PAGE_SIZE`` tasks until all results
    are consumed, avoiding a single multi-MB response that caused OOMs
    with 300+ tasks (CRITICAL-001).

    Args:
        client: httpx client.
        base_url: Server base URL.
        statuses: Status keys to include in the result dict.  Defaults to
            ["open", "claimed", "done", "failed", "closed"].  Every task is
            fetched regardless; this only decides which keys are guaranteed
            present (possibly empty) in the result.

    Returns:
        Dict mapping status string -> list of Tasks.  Always includes keys for
        every requested status even if the list is empty.
        NOTE: "open" here includes tasks with unmet dependencies; callers
        that need the dependency-filtered view should apply their own dep check.
    """
    if statuses is None:
        # "closed" is in the default set so the key always exists rather than
        # appearing only when the run happens to have archived something. A
        # caller that reads it to decide whether any task reached a terminal
        # state cannot tell an absent key from an empty one (#5968).
        statuses = ["open", "claimed", "done", "failed", "closed"]
    by_status: dict[str, list[Task]] = {s: [] for s in statuses}

    offset = 0
    while True:
        resp = client.get(
            f"{base_url}/tasks",
            params={"limit": _FETCH_PAGE_SIZE, "offset": offset},
        )
        resp.raise_for_status()
        body = resp.json()

        # Support both paginated (dict with "tasks") and legacy (bare list) responses
        if isinstance(body, dict):
            paginated = cast("dict[str, Any]", body)
            tasks_raw: list[dict[str, Any]] = paginated.get("tasks", [])
            total: int = paginated.get("total", 0)
        else:
            # Legacy: server returned a plain list (pre-pagination)
            tasks_raw = cast("list[dict[str, Any]]", body)
            total = len(tasks_raw)

        for raw in tasks_raw:
            task = _task_from_dict(raw)
            key = task.status.value
            if key not in by_status:
                by_status[key] = []
            by_status[key].append(task)

        offset += len(tasks_raw)
        # Stop when we've fetched everything or the page was empty
        if not tasks_raw or offset >= total:
            break

    return by_status


def fail_task(client: httpx.Client, base_url: str, task_id: str, reason: str) -> None:
    """POST /tasks/{task_id}/fail to mark a task as failed.

    Args:
        client: httpx client.
        base_url: Server base URL.
        task_id: ID of the task to fail.
        reason: Why the task failed.
    """
    client.post(f"{base_url}/tasks/{task_id}/fail", json={"reason": reason}).raise_for_status()


def release_task(client: httpx.Client, base_url: str, task_id: str, reason: str) -> None:
    """POST /tasks/{task_id}/release to hand a claimed task back to the open pool.

    Unlike :func:`fail_task` the task is not failed: no retry is created and
    its retry budget is untouched.

    Args:
        client: httpx client.
        base_url: Server base URL.
        task_id: ID of the claimed task.
        reason: Why the claim is handed back.
    """
    client.post(f"{base_url}/tasks/{task_id}/release", json={"reason": reason}).raise_for_status()


def block_task(client: httpx.Client, base_url: str, task_id: str, reason: str) -> None:
    """POST /tasks/{task_id}/block to mark a task as blocked (requires human intervention).

    Args:
        client: httpx client.
        base_url: Server base URL.
        task_id: ID of the task to block.
        reason: Why the task is blocked.
    """
    client.post(f"{base_url}/tasks/{task_id}/block", json={"reason": reason}).raise_for_status()


def fetch_active_holds(client: httpx.Client, base_url: str) -> list[dict[str, Any]]:
    """GET /orchestrator/holds and return the active hold list.

    Used by the orchestrator's quiescence check (``orchestrator.py``) to
    decide whether to skip a self-stop even when ``open_tasks == 0`` and
    ``active_agents == 0`` - see ``bernstein.core.orchestration.holds`` for
    the hold/release registry this reads from.

    Args:
        client: httpx client.
        base_url: Server base URL.

    Returns:
        List of hold dicts (``{id, reason, created_at, ttl_seconds,
        expires_at}``). Empty list on any error - a hold-fetch failure must
        never itself block the orchestrator's quiescence decision; it just
        means holds are treated as absent for this tick.
    """
    try:
        resp = client.get(f"{base_url}/orchestrator/holds")
        resp.raise_for_status()
        body = resp.json()
        holds = cast("list[dict[str, Any]]", body.get("holds", []))
        logger.debug("fetch_active_holds: %d active hold(s)", len(holds))
        return holds
    except Exception as exc:  # intentional-broad-except: must never block the tick loop
        logger.warning(
            "fetch_active_holds: failed to fetch holds from %s (%s) - treating as no active holds", base_url, exc
        )
        return []


def close_task(client: httpx.Client, base_url: str, task_id: str) -> None:
    """POST /tasks/{task_id}/close to mark a verified task as closed.

    Args:
        client: httpx client.
        base_url: Server base URL.
        task_id: ID of the task to close.
    """
    client.post(f"{base_url}/tasks/{task_id}/close", json={}).raise_for_status()


def complete_task(
    client: httpx.Client,
    base_url: str,
    task_id: str,
    result_summary: str,
    *,
    max_retries: int = 3,
) -> None:
    """POST /tasks/{task_id}/complete to mark a task as done.

    Retries with exponential backoff (1s, 2s, 4s) when the task server is
    temporarily unreachable, so a transient outage does not silently lose
    completion events.

    Args:
        client: httpx client.
        base_url: Server base URL.
        task_id: ID of the task to complete.
        result_summary: Human-readable summary of what was accomplished.
        max_retries: Number of retry attempts on transient errors (default 3).

    Raises:
        httpx.HTTPStatusError: If the request fails after all retries.
        httpx.TransportError: If the server is unreachable after all retries.
    """
    import httpx as _httpx

    for attempt in range(max_retries + 1):
        try:
            resp = client.post(
                f"{base_url}/tasks/{task_id}/complete",
                json={"result_summary": result_summary},
            )
            resp.raise_for_status()
            return
        except (_httpx.TransportError, _httpx.TimeoutException) as exc:
            if attempt < max_retries:
                delay = 2**attempt  # 1s, 2s, 4s
                logger.warning(
                    "complete_task %s attempt %d/%d failed (server unreachable): %s - retrying in %ds",
                    task_id,
                    attempt + 1,
                    max_retries + 1,
                    exc,
                    delay,
                )
                time.sleep(delay)
            else:
                logger.error(
                    "complete_task %s failed after %d attempts: %s",
                    task_id,
                    max_retries + 1,
                    exc,
                )
                raise


def prioritize_starving_roles(
    batches: list[list[Task]],
    alive_per_role: dict[str, int],
) -> list[list[Task]]:
    """Re-order batches so that roles with zero alive agents come first.

    Within each group (starving vs. non-starving) the original ordering
    produced by :func:`group_by_role` is preserved (stable sort).

    This prevents a scenario where a well-served role is still under its
    per-role cap and happens to appear first in the round-robin sequence,
    consuming the last available agent slot before a role with **no** agents
    gets one.

    Args:
        batches: Batches from :func:`group_by_role`, in round-robin order.
        alive_per_role: Number of alive (non-dead) agents per role.  Roles
            that have never had an agent are absent from this mapping and
            are treated as having zero alive agents (i.e. starving).

    Returns:
        Re-ordered list with starving-role batches first.  The caller's
        ``batches`` reference is not mutated.
    """
    if not alive_per_role:
        return batches

    def _starving_sort_key(b: list[Task]) -> int:
        if not b:
            return 1
        if alive_per_role.get(b[0].role, 0) == 0:
            return 0
        return 1

    return sorted(batches, key=_starving_sort_key)


def _build_file_affinity_groups(
    role_tasks: list[Task],
    agent_affinity: dict[str, str],
) -> list[list[Task]]:
    """Group tasks by transitive file-ownership overlap.

    Tasks that touch overlapping files are merged into the same group so
    a single agent handles all of them, preventing file-level conflicts.

    Args:
        role_tasks: Pre-sorted tasks for a single role.
        agent_affinity: Effective agent affinity map (task_id -> agent_id).

    Returns:
        List of affinity groups (each a list of tasks).
    """
    affinity_groups: list[list[Task]] = []
    for task in role_tasks:
        task_files = set(task.owned_files)
        matching_groups: list[int] = []
        merged_tasks = [task]
        if task_files:
            for i, group in enumerate(affinity_groups):
                group_files: set[str] = set().union(*(set(t.owned_files) for t in group))  # type: ignore[reportUnknownVariableType]
                # A bridge must be compatible with every group already selected.
                if task_files & group_files and _groups_can_merge(group, merged_tasks, agent_affinity):
                    matching_groups.append(i)
                    merged_tasks.extend(group)

        if matching_groups:
            first_idx = matching_groups[0]
            affinity_groups[first_idx].append(task)
            for other_idx in sorted(matching_groups[1:], reverse=True):
                affinity_groups[first_idx].extend(affinity_groups.pop(other_idx))
        else:
            affinity_groups.append([task])
    return affinity_groups


def _merge_agent_affinity_groups(
    affinity_groups: list[list[Task]],
    agent_affinity: dict[str, str],
) -> None:
    """Merge affinity groups that share a preferred agent (in-place).

    Tasks downstream of a completed task carry a preferred_agent_id hint;
    grouping them together ensures a single new agent handles all of them.
    """
    if not agent_affinity:
        return
    agent_to_group_indices: dict[str, list[int]] = defaultdict(list)
    for idx, group in enumerate(affinity_groups):
        for task in group:
            preferred = agent_affinity.get(task.id)
            if preferred:
                agent_to_group_indices[preferred].append(idx)
                break
    for group_indices in agent_to_group_indices.values():
        if len(group_indices) <= 1:
            continue
        first_idx = group_indices[0]
        for other_idx in sorted(group_indices[1:], reverse=True):
            if other_idx < len(affinity_groups) and _groups_can_merge(
                affinity_groups[first_idx],
                affinity_groups[other_idx],
                agent_affinity,
            ):
                affinity_groups[first_idx].extend(affinity_groups.pop(other_idx))


def _pack_affinity_groups_into_batches(
    affinity_groups: list[list[Task]],
    max_per_batch: int,
    agent_affinity: dict[str, str],
) -> list[list[Task]]:
    """Pack affinity groups into batches of up to max_per_batch tasks.

    Small groups are packed into existing batches when possible;
    large groups get their own batch(es).
    """
    batches: list[list[Task]] = []
    for group in affinity_groups:
        added = False
        if len(group) < max_per_batch:
            for batch in batches:
                if len(batch) + len(group) <= max_per_batch and _groups_can_merge(
                    batch,
                    group,
                    agent_affinity,
                ):
                    batch.extend(group)
                    added = True
                    break
        if not added:
            for i in range(0, len(group), max_per_batch):
                batches.append(group[i : i + max_per_batch])
    return batches


def group_by_role(
    tasks: list[Task],
    max_per_batch: int,
    alive_per_role: dict[str, int] | None = None,
    priority_overrides: dict[str, int] | None = None,
    task_created_at: dict[str, float] | None = None,
    agent_affinity: dict[str, str] | None = None,
    cost_estimates: dict[str, float] | None = None,
    budget_remaining_usd: float | None = None,
    *,
    age_threshold_seconds: float | None = None,
    boost_amount: int | None = None,
    max_age_boost: int | None = None,
) -> list[list[Task]]:
    """Group open tasks by role into batches of up to max_per_batch.

    Tasks are sorted by priority (ascending, 1=critical first) within each
    role before batching. Upgrade proposal tasks get a priority boost
    (effective priority reduced by 1) to ensure self-evolution tasks are
    processed promptly.

    Batches are interleaved in round-robin order across roles so that no
    single role monopolises all agent slots. Within each round, the most
    critical role (lowest priority value) is emitted first, preserving
    priority ordering while guaranteeing fair distribution.

    If alive_per_role is provided, batches are further reordered to prioritize
    roles with zero alive agents (starving roles) before well-served roles.

    Fair scheduling: tasks waiting longer than priority_age_threshold_s
    get their effective priority boosted up to max_priority_age_boost steps
    to prevent P1 tasks from indefinitely starving P2/P3 tasks (#4675).

    Agent affinity: when agent_affinity is provided, tasks that prefer the same
    agent (downstream of a completed task) are merged into the same affinity
    group so they are spawned together and share context.

    Example: backend(5 tasks) + qa(3 tasks) → [b1,q1, b2,q2, b3,q3, b4, b5]
    The orchestrator iterates this list and stops at max_agents, so qa never
    starves even though backend has more work.

    Args:
        tasks: Open tasks to batch.
        max_per_batch: Maximum tasks per batch (typically 1-3).
        alive_per_role: Optional map of role -> alive agent count. If provided,
            batches are reordered to prioritize starving roles.
        priority_overrides: Optional per-task effective priority overrides.
            Used by the orchestrator for temporary critical-path promotion
            without mutating persisted task priority.
        task_created_at: Optional map of task_id -> creation timestamp.
            Used for fair scheduling to age-boost older tasks.
        agent_affinity: Optional map of task_id -> preferred_agent_id. Tasks
            sharing the same preferred agent are merged into a single affinity
            group so they are batched together when possible.
        cost_estimates: Optional per-task estimated spawn costs. When present,
            tasks with the same effective priority are ordered by descending cost
            so expensive work runs earlier while budget is still available.
        budget_remaining_usd: Current budget remaining. Used only to disable the
            cost-aware secondary sort once no spend remains.
        age_threshold_seconds: Optional override for age threshold in seconds.
        boost_amount: Optional override for priority boost step per threshold period.
        max_age_boost: Optional override for maximum cumulative priority boost steps.

    Returns:
        List of batches, each a list of same-role tasks, round-robin interleaved.
        If alive_per_role is provided, starving roles come first.
    """
    effective_agent_affinity = _apply_task_affinity_hints(tasks, agent_affinity)

    by_role: dict[str, list[Task]] = defaultdict(list)
    for task in tasks:
        by_role[task.role].append(task)

    # Calculate current time for age-based priority boosting
    current_time = time.time() if task_created_at else None
    effective_threshold = (
        age_threshold_seconds
        if age_threshold_seconds is not None
        else getattr(ORCHESTRATOR, "priority_age_threshold_s", _PRIORITY_AGE_THRESHOLD_SECONDS)
    )
    effective_boost_amount = (
        boost_amount
        if boost_amount is not None
        else getattr(ORCHESTRATOR, "priority_boost_step", _PRIORITY_BOOST_AMOUNT)
    )
    effective_max_boost = (
        max_age_boost
        if max_age_boost is not None
        else getattr(ORCHESTRATOR, "max_priority_age_boost", _MAX_PRIORITY_AGE_BOOST)
    )

    def _sort_key(t: Task) -> tuple[float, float, float, int, str]:
        # Priority boost for upgrade proposals: subtract 1 from priority value
        # (lower = higher priority). Second element is original priority for ties.
        priority_boost = t.priority - 1 if t.task_type == TaskType.UPGRADE_PROPOSAL else t.priority

        # Apply priority overrides if provided
        if priority_overrides is not None and t.id in priority_overrides:
            priority_boost = priority_overrides[t.id]

        # Fair scheduling: boost priority of tasks that have been waiting too long
        age_boost = 0
        created_at = known_task_epoch(task_created_at.get(t.id)) if task_created_at else 0.0
        if current_time is not None and created_at > 0:
            age_seconds = current_time - created_at
            if effective_threshold > 0 and age_seconds > effective_threshold:
                # Boost priority by boost_amount for each threshold period exceeded, capped at max_age_boost
                raw_boost = int(age_seconds / effective_threshold) * effective_boost_amount
                age_boost = min(raw_boost, effective_max_boost) if effective_max_boost is not None else raw_boost

        # Effective priority: lower is better
        effective_priority = priority_boost - age_boost
        estimated_cost = 0.0
        budget_has_room = (
            budget_remaining_usd is None or budget_remaining_usd == float("inf") or budget_remaining_usd > 0.0
        )
        if cost_estimates is not None and budget_has_room:
            estimated_cost = float(cost_estimates.get(t.id, 0.0))

        return (
            effective_priority,
            -estimated_cost,
            t.priority,
            -age_boost,
            t.id,
        )

    # Build per-role batch queues, sorted by priority within each role
    role_batch_queues: dict[str, list[list[Task]]] = {}
    for role, role_tasks in by_role.items():
        role_tasks.sort(key=_sort_key)
        affinity_groups = _build_file_affinity_groups(role_tasks, effective_agent_affinity)
        _merge_agent_affinity_groups(affinity_groups, effective_agent_affinity)
        role_batch_queues[role] = _pack_affinity_groups_into_batches(
            affinity_groups,
            max_per_batch,
            effective_agent_affinity,
        )

    # Round-robin interleave: emit one batch per role per round.
    # Within each round, the most critical roles (lowest priority value) go first.
    result: list[list[Task]] = []
    while any(role_batch_queues.values()):
        round_batches: list[list[Task]] = [
            role_batch_queues[role].pop(0) for role in role_batch_queues if role_batch_queues[role]
        ]
        round_batches.sort(key=lambda b: b[0].priority)
        result.extend(round_batches)

    # If alive_per_role info is available, prioritize starving roles
    if alive_per_role is not None:
        result = prioritize_starving_roles(result, alive_per_role)

    return result


# ---------------------------------------------------------------------------
# Backlog parsing
# ---------------------------------------------------------------------------


def parse_backlog_file(filename: str, content: str) -> dict[str, Any]:
    """Parse a backlog markdown file into a task creation payload.

    Extracts title, role, priority, and description from the markdown.
    Falls back to safe defaults for any missing fields.

    Args:
        filename: The filename (e.g. "100-fix-the-bug.md"), used to derive a
            slug for the title when no H1 heading is found.
        content: Full markdown text of the backlog file.

    Returns:
        Dict suitable for POST /tasks.

    Raises:
        BacklogParseError: The file declares a malformed ``artifact_spec``
            block (#3110). Fail-closed on purpose: the defaults fallback below
            applies to files that are not task files at all, never to a task
            file whose declaration is wrong - that would silently turn a
            declared artifact task into a code_diff task.
    """
    parsed = parse_backlog_text(filename, content)
    if parsed is None:
        title = filename.replace(".md", "").replace("-", " ")
        return {
            "title": title,
            "description": content.strip(),
            "role": "backend",
            "priority": 2,
            "scope": "medium",
            "complexity": "medium",
        }
    return parsed.to_task_payload()


# ---------------------------------------------------------------------------
# Cost tracking helpers
# ---------------------------------------------------------------------------

# Cache for compute_total_spent: maps absolute metrics_dir path ->
# (cached_total, {file_path_str: (mtime_ns, file_total)}).
total_spent_cache: dict[str, tuple[float, dict[str, tuple[int, float]]]] = {}


def _parse_file_total(jsonl_file: Path) -> float:
    """Parse cost contributions from a single cost_efficiency JSONL file.

    Streams line-by-line to avoid loading the entire file into memory
    (files can grow to 100MB+ during long runs).
    """
    file_total = 0.0
    with suppress(OSError), jsonl_file.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                point = json.loads(line)
                if "task_id" in point.get("labels", {}):
                    file_total += point.get("value", 0.0)
            except json.JSONDecodeError:
                continue
    return file_total


def compute_total_spent(workdir: Path) -> float:
    """Sum cost_efficiency metric values recorded for individual tasks.

    Reads all cost_efficiency_*.jsonl files in .sdd/metrics/ and returns the
    total cost in USD for entries that have a ``task_id`` label, avoiding
    double-counting the per-agent average entries that lack that label.

    Results are mtime-cached: files that have not changed since the last call
    are not re-read, making repeated calls on an unchanged metrics directory
    effectively free.

    Args:
        workdir: Project root directory.

    Returns:
        Total USD spent as recorded in metrics files.
    """
    metrics_dir = workdir / ".sdd" / "metrics"
    cache_key = str(metrics_dir)
    cached_total, cached_file_data = total_spent_cache.get(cache_key, (0.0, {}))

    try:
        current_files = list(metrics_dir.glob("cost_efficiency_*.jsonl"))
    except OSError:
        return cached_total

    current_paths = {str(f) for f in current_files}
    cached_paths = set(cached_file_data.keys())

    # If any previously-seen file was removed, subtract its contribution
    # from the cached total incrementally.
    removed_paths = cached_paths - current_paths
    total = cached_total
    new_file_data: dict[str, tuple[int, float]] = cached_file_data.copy()
    for removed in removed_paths:
        _, old_file_total = new_file_data.pop(removed)
        total -= old_file_total

    for jsonl_file in current_files:
        path_str = str(jsonl_file)
        try:
            mtime_ns = jsonl_file.stat().st_mtime_ns
        except OSError:
            continue

        cached_entry = new_file_data.get(path_str)
        if cached_entry is not None and cached_entry[0] == mtime_ns:
            # File unchanged - skip re-parsing.
            continue

        # Subtract old contribution for this file (if any), then add new.
        old_file_total = cached_entry[1] if cached_entry is not None else 0.0
        new_file_total = _parse_file_total(jsonl_file)
        total += new_file_total - old_file_total
        new_file_data[path_str] = (mtime_ns, new_file_total)

    total_spent_cache[cache_key] = (total, new_file_data)
    return total


# ---------------------------------------------------------------------------
# Context collapse integration (T418)
# ---------------------------------------------------------------------------


def collapse_prompt_sections(
    sections: list[tuple[str, str]],
    token_budget: int = 50_000,
    *,
    task_ids: list[str] | None = None,
) -> tuple[list[tuple[str, str]], CollapseResult]:
    """Apply staged context collapse to prompt sections before spawn (T418).

    This function is designed to be called from the orchestrator tick
    pipeline right before building the final spawn prompt.  It invokes
    the three-stage collapse (truncate → drop → strip metadata) so that
    retries start from a smaller, valid prompt rather than failing with
    an oversized context window.

    Args:
        sections: Ordered list of (section_name, content) pairs from the
            spawn prompt builder.
        token_budget: Maximum allowed estimated token count.  Defaults to
            50,000 (~50% of a 100k-token context window).
        task_ids: Task IDs for log context (optional).

    Returns:
        Tuple of:
        - Collapsed sections: ready for the CLI adapter.
        - CollapseResult: diagnostics (token counts, steps, within_budget).
    """
    task_ctx = f" for tasks {task_ids}" if task_ids else ""
    total_tokens = sum(max(0, len(c) // 4) for _, c in sections)
    if total_tokens <= token_budget:
        # Build a within-budget result without performing any collapse
        from bernstein.core.context_collapse import CollapseResult

        result = CollapseResult(
            sections=sections,
            original_tokens=total_tokens,
            compressed_tokens=total_tokens,
            steps=[],
            within_budget=True,
        )
        logger.debug(
            "Prompt sections for tick within budget%s: %d tokens (limit %d)",
            task_ctx,
            total_tokens,
            token_budget,
        )
        return sections, result

    # "token" here counts LLM context tokens, not credentials.
    # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
    logger.info(
        "Prompt sections exceed token budget%s: %d > %d tokens - applying staged collapse",
        task_ctx,
        total_tokens,
        token_budget,
    )
    result = staged_context_collapse(sections, token_budget=token_budget)

    if not result.within_budget:
        logger.warning(
            "Context collapse still over budget%s after all stages: %d > %d tokens; "
            "critical sections alone exceed the budget",
            task_ctx,
            result.compressed_tokens,
            token_budget,
        )
    else:
        freed = result.original_tokens - result.compressed_tokens
        # "token" here counts LLM context tokens, not credentials.
        # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
        logger.info(
            "Context collapse freed %d tokens%s (%d → %d, %.0f%% reduction)",
            freed,
            task_ctx,
            result.original_tokens,
            result.compressed_tokens,
            (freed / max(1, result.original_tokens)) * 100,
        )

    return result.sections, result


def partition_best_of_n(tasks: list[Task]) -> tuple[list[Task], list[tuple[Task, int]]]:
    """Split *tasks* into ``(single_agent, fan_out)`` lists.

    The fan-out list pairs each opted-in task with its clamped K so the
    caller can hand them to a :class:`bernstein.core.orchestration.best_of_n.BestOfNRunner`
    instead of the legacy single-agent path.  When the global flag is
    off, every task lands in ``single_agent`` and the fan-out list is
    empty - the legacy assignment loop is unaffected.
    """
    single: list[Task] = []
    fan_out: list[tuple[Task, int]] = []
    for task in tasks:
        if is_best_of_n(task):
            fan_out.append((task, task_n(task)))
        else:
            single.append(task)
    return single, fan_out
