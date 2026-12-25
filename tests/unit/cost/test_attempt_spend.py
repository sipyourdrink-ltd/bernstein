"""Every task attempt's spend is reported exactly once (issue #8478)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from bernstein.cli.cost import cost_cmd
from click.testing import CliRunner

from bernstein.core.cost.attempt_spend import cost_per_accepted_task, unique_attempt_records
from bernstein.core.routes.quality import _read_current_spend
from bernstein.evolution.aggregator import TaskMetrics

if TYPE_CHECKING:
    from pathlib import Path


def _attempt(attempt_id: str | None, *, passed: bool = False, cost: float = 1.0, **extra: Any) -> dict[str, Any]:
    return {
        "task_id": "t1",
        "attempt_id": attempt_id,
        "provider": "claude",
        "model": "sonnet",
        "cost_usd": cost,
        "janitor_passed": passed,
        **extra,
    }


FOUR_ATTEMPTS = [_attempt("a1"), _attempt("a2"), _attempt("a3"), _attempt("a4", passed=True)]


def _write_metrics(sdd: Path, records: list[dict[str, Any]], archive: list[dict[str, Any]] | None = None) -> Path:
    metrics = sdd / "metrics"
    metrics.mkdir(parents=True)
    (metrics / "tasks.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    if archive:
        (sdd / "archive").mkdir()
        (sdd / "archive" / "tasks.jsonl").write_text("\n".join(json.dumps(r) for r in archive))
    return metrics


def test_report_and_quality_route_count_every_attempt_once(tmp_path: Path) -> None:
    archive = [{"task_id": "t1", "status": "done", "cost_usd": 1.0}]
    metrics = _write_metrics(tmp_path / ".sdd", [*FOUR_ATTEMPTS, FOUR_ATTEMPTS[-1]], archive)

    result = CliRunner().invoke(cost_cmd, ["--metrics-dir", str(metrics), "--json"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["totals"]["cost_usd"] == pytest.approx(4.0)
    assert data["totals"]["tasks"] == 1
    assert data["cost_per_accepted_task"] == [
        {
            "adapter": "claude",
            "model": "sonnet",
            "cost_usd": 4.0,
            "accepted_tasks": 1,
            "cost_per_accepted_task_usd": 4.0,
        }
    ]
    assert _read_current_spend(metrics) == pytest.approx(4.0)


def test_table_shows_no_number_when_nothing_was_accepted(tmp_path: Path) -> None:
    metrics = _write_metrics(tmp_path / ".sdd", [_attempt("a1"), _attempt("a2")])
    result = CliRunner().invoke(cost_cmd, ["--metrics-dir", str(metrics)])
    assert result.exit_code == 0, result.output
    assert "Cost per accepted task" in result.output
    assert cost_per_accepted_task([_attempt("a1")])[0]["cost_per_accepted_task_usd"] is None


def test_repeat_report_of_one_attempt_keeps_the_recovered_cost() -> None:
    records = unique_attempt_records([_attempt("a1", cost=2.0), _attempt("a1", cost=0.0, passed=True)])
    assert len(records) == 1
    assert records[0]["cost_usd"] == 2.0
    assert records[0]["janitor_passed"] is True


def test_records_without_attempt_id_keep_the_latest_per_task() -> None:
    assert unique_attempt_records([_attempt(None), _attempt(None, cost=3.0)]) == [_attempt(None, cost=3.0)]


def test_archive_summary_is_used_only_without_metric_records() -> None:
    archive = [{"task_id": "t1", "cost_usd": 1.0}, {"task_id": "t2", "cost_usd": 5.0}]
    records = unique_attempt_records([_attempt("a1")], archive)
    assert sorted(r["cost_usd"] for r in records) == [1.0, 5.0]
    assert {r["task_id"] for r in records} == {"t1", "t2"}


def test_metric_record_persists_the_attempt_id() -> None:
    metrics = TaskMetrics(timestamp=1.0, task_id="t1", role="backend", attempt_id="backend-1")
    assert metrics.to_dict()["attempt_id"] == "backend-1"
