"""Check the Compose Grafana dashboard against its Bernstein scrape."""

from __future__ import annotations

import json
import re
import runpy
from pathlib import Path

from prometheus_client.parser import text_string_to_metric_families

from bernstein.core.observability import prometheus


def test_compose_dashboard_queries_match_prometheus_scrape() -> None:
    before = prometheus.generate_latest(prometheus.registry)
    # The status sync keeps both the registry and counter deltas at module scope.
    metrics = runpy.run_path(prometheus.__file__)
    metrics["update_metrics_from_status"](
        {
            "open": 2,
            "done": 3,
            "failed": 1,
            "total_cost_usd": 4.0,
            "per_role": [{"role": "backend", "claimed": 1, "done": 3, "failed": 1}],
        }
    )
    scrape = prometheus.generate_latest(metrics["registry"]).decode()
    assert prometheus.generate_latest(prometheus.registry) == before
    samples = [sample for family in text_string_to_metric_families(scrape) for sample in family.samples]
    dashboard_file = Path(__file__).resolve().parents[2] / "deploy/grafana/dashboard.json"
    dashboard = json.loads(dashboard_file.read_text(encoding="utf-8"))
    unmatched = []

    for panel in dashboard["panels"]:
        for target in panel.get("targets", []):
            for name, selector in re.findall(r"\b(bernstein_\w+)(?:\{([^}]+)\})?", target["expr"]):
                exact_labels = dict(re.findall(r'(\w+)="([^"]+)"', selector))
                if not any(sample.name == name and exact_labels.items() <= sample.labels.items() for sample in samples):
                    unmatched.append((panel["title"], name, selector))

    assert not unmatched


def test_compose_dashboard_task_totals_select_aggregate_series() -> None:
    dashboard_file = Path(__file__).resolve().parents[2] / "deploy/grafana/dashboard.json"
    dashboard = json.loads(dashboard_file.read_text(encoding="utf-8"))
    task_selectors = [
        selector
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
        for selector in re.findall(r"\bbernstein_tasks_total(?:\{([^}]+)\})?", target["expr"])
    ]
    assert task_selectors
    assert all('role="all"' in selector for selector in task_selectors)
    total = next(panel for panel in dashboard["panels"] if panel["id"] == 1)
    assert total["title"] == "Done + Failed"
    assert total["targets"][0]["expr"] == 'sum(bernstein_tasks_total{status=~"done|failed",role="all"})'
