"""Count the spend of every task attempt exactly once (issue #8478).

``.sdd/metrics/tasks.jsonl`` holds one record per completion event. A task that
was retried has several records, and more than one code path can report the
same attempt, so neither "last record per task" nor "sum of all records" is the
real spend. Records carry ``attempt_id`` (the agent session that ran the
attempt), which makes ``(task_id, attempt_id)`` the unit that is counted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

_SPEND_FIELDS = ("cost_usd", "tokens_prompt", "tokens_completion")


def _cost(record: dict[str, Any]) -> float:
    return float(record.get("cost_usd", 0.0) or 0.0)


def unique_attempt_records(
    metric_records: Iterable[dict[str, Any]],
    archive_records: Iterable[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Return one record per task attempt.

    - Records that share a task and attempt id describe one attempt. The latest
      one wins, but it keeps the higher spend: a late completion may report zero
      for an attempt whose cost was already recovered.
    - Records written before ``attempt_id`` existed cannot be told apart, so the
      latest one per task is kept, as before.
    - An archive record is a per-task summary of the same spend. It is used only
      for tasks that have no metric record.
    - Records without a task id are all kept.
    """
    attempts: dict[tuple[str, str], dict[str, Any]] = {}
    anonymous: list[dict[str, Any]] = []
    for record in metric_records:
        task_id = str(record.get("task_id") or "").strip()
        if not task_id:
            anonymous.append(record)
            continue
        attempt_id = str(record.get("attempt_id") or "")
        key = (task_id, attempt_id)
        previous = attempts.get(key)
        if attempt_id and previous is not None and _cost(previous) > _cost(record):
            record = {**record, **{field: previous.get(field, 0) for field in _SPEND_FIELDS}}
        attempts[key] = record

    measured = {task_id for task_id, _ in attempts}
    archived: dict[str, dict[str, Any]] = {}
    for record in archive_records:
        task_id = str(record.get("task_id") or "").strip()
        if not task_id:
            anonymous.append(record)
        elif task_id not in measured:
            archived[task_id] = record
    return [*archived.values(), *attempts.values(), *anonymous]


def cost_per_accepted_task(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return spend per accepted task for each adapter and model.

    Failed attempts count towards the cost of the adapter and model that ran
    them. ``cost_per_accepted_task_usd`` is ``None`` when nothing was accepted.
    Records without a janitor verdict (archive summaries) are left out.

    Args:
        records: Attempt records from :func:`unique_attempt_records`.
    """
    spend: dict[tuple[str, str], float] = {}
    accepted: dict[tuple[str, str], set[str]] = {}
    for record in records:
        if "janitor_passed" not in record:
            continue
        key = (str(record.get("provider") or "unknown"), str(record.get("model") or "unknown"))
        spend[key] = spend.get(key, 0.0) + _cost(record)
        tasks = accepted.setdefault(key, set())
        if record["janitor_passed"] and record.get("task_id"):
            tasks.add(str(record["task_id"]))
    return [
        {
            "adapter": adapter,
            "model": model,
            "cost_usd": round(cost, 6),
            "accepted_tasks": len(accepted[adapter, model]),
            "cost_per_accepted_task_usd": (
                round(cost / len(accepted[adapter, model]), 6) if accepted[adapter, model] else None
            ),
        }
        for (adapter, model), cost in sorted(spend.items(), key=lambda item: (-item[1], item[0]))
    ]
