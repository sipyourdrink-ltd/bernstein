"""Grafana dashboard JSON template generator for Bernstein metrics."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path


def generate_grafana_dashboard(datasource: str = "Prometheus") -> dict[str, Any]:
    """Generate Grafana dashboard JSON template for Bernstein metrics.

    Args:
        datasource: Prometheus datasource name.

    Returns:
        Grafana dashboard JSON as dictionary.
    """
    return {
        "dashboard": {
            "id": None,
            "uid": "bernstein-metrics",
            "title": "Bernstein Orchestration Metrics",
            "tags": ["bernstein", "orchestration"],
            "timezone": "browser",
            "schemaVersion": 38,
            "version": 1,
            "refresh": "30s",
            "panels": [
                _create_task_completion_panel(datasource),
                _create_agent_status_panel(datasource),
                _create_cost_tracking_panel(datasource),
                _create_queue_depth_panel(datasource),
            ],
            "time": {"from": "now-6h", "to": "now"},
            "templating": {"list": []},
        }
    }


def _create_task_completion_panel(datasource: str) -> dict[str, Any]:
    """Create task completion rate panel."""
    return {
        "id": 1,
        "type": "timeseries",
        "title": "Task Completion Rate",
        "datasource": datasource,
        "gridPos": {"h": 8, "w": 12, "x": 0, "y": 0},
        "targets": [
            {
                "expr": 'rate(bernstein_tasks_total{status="done",role="all"}[5m]) * 60',
                "legendFormat": "Completed",
                "refId": "A",
            },
            {
                "expr": 'rate(bernstein_tasks_total{status="failed",role="all"}[5m]) * 60',
                "legendFormat": "Failed",
                "refId": "B",
            },
        ],
        "fieldConfig": {"defaults": {"custom": {"axisLabel": "Tasks/min"}}},
    }


def _create_agent_status_panel(datasource: str) -> dict[str, Any]:
    """Create agent status panel."""
    return {
        "id": 2,
        "type": "stat",
        "title": "Active Agents",
        "datasource": datasource,
        "gridPos": {"h": 4, "w": 6, "x": 12, "y": 0},
        "targets": [
            {
                "expr": "sum(bernstein_agents_active)",
                "legendFormat": "Active",
                "refId": "A",
            }
        ],
        "colorMode": "value",
        "graphMode": "area",
        "mappings": [],
        "thresholds": {
            "mode": "absolute",
            "steps": [
                {"color": "green", "value": None},
                {"color": "yellow", "value": 5},
                {"color": "red", "value": 10},
            ],
        },
    }


def _create_cost_tracking_panel(datasource: str) -> dict[str, Any]:
    """Create cost tracking panel."""
    return {
        "id": 3,
        "type": "timeseries",
        "title": "Cost Tracking (USD)",
        "datasource": datasource,
        "gridPos": {"h": 8, "w": 12, "x": 12, "y": 4},
        "targets": [
            {
                "expr": 'bernstein_cost_usd_total{adapter="total"}',
                "legendFormat": "Total Cost",
                "refId": "A",
            },
            {
                "expr": 'increase(bernstein_cost_usd_total{adapter="total"}[1h])',
                "legendFormat": "Cost (past hour)",
                "refId": "B",
            },
        ],
        "fieldConfig": {"defaults": {"unit": "currencyUSD"}},
    }


def _create_queue_depth_panel(datasource: str) -> dict[str, Any]:
    """Create the current count of tasks waiting to be claimed."""
    return {
        "id": 4,
        "type": "stat",
        "title": "Task Queue Depth",
        "datasource": datasource,
        "gridPos": {"h": 4, "w": 6, "x": 18, "y": 0},
        "targets": [
            {
                "expr": "bernstein_task_queue_depth",
                "legendFormat": "Waiting",
                "instant": True,
                "range": False,
                "refId": "A",
            }
        ],
    }


def save_dashboard(output_path: Path, datasource: str = "Prometheus") -> Path:
    """Save Grafana dashboard JSON to file.

    Args:
        output_path: Path to save dashboard JSON.
        datasource: Prometheus datasource name.

    Returns:
        Path to saved file.
    """
    dashboard = generate_grafana_dashboard(datasource)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(dashboard, indent=2))
    return output_path
