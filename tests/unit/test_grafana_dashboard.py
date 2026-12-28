"""Tests for Grafana dashboard generator."""

from __future__ import annotations

import json
import re
import runpy
from pathlib import Path

from bernstein.core.grafana_dashboard import (
    generate_grafana_dashboard,
    save_dashboard,
)
from prometheus_client.parser import text_string_to_metric_families

from bernstein.core.observability import prometheus


class TestGrafanaDashboard:
    """Test Grafana dashboard generation."""

    def test_generate_dashboard_structure(self) -> None:
        """Test dashboard has correct structure."""
        dashboard = generate_grafana_dashboard()

        assert "dashboard" in dashboard
        assert dashboard["dashboard"]["title"] == "Bernstein Orchestration Metrics"
        assert dashboard["dashboard"]["tags"] == ["bernstein", "orchestration"]

    def test_dashboard_has_panels(self) -> None:
        """Test dashboard has required panels."""
        dashboard = generate_grafana_dashboard()

        panels = dashboard["dashboard"]["panels"]
        assert len(panels) >= 4

        # Check for expected panel types
        panel_types = [p["type"] for p in panels]
        assert "timeseries" in panel_types
        assert "stat" in panel_types or "gauge" in panel_types

    def test_dashboard_has_datasource(self) -> None:
        """Test dashboard datasource configuration."""
        dashboard = generate_grafana_dashboard(datasource="MyPrometheus")

        for panel in dashboard["dashboard"]["panels"]:
            assert panel["datasource"] == "MyPrometheus"

    def test_dashboard_queries_match_prometheus_scrape(self) -> None:
        """Use the /metrics status sync with a fresh registry and counter history."""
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
        sample_names = {sample.name for family in text_string_to_metric_families(scrape) for sample in family.samples}
        panels = generate_grafana_dashboard()["dashboard"]["panels"]
        queried_names = {
            name
            for panel in panels
            for target in panel["targets"]
            for name in re.findall(r"\bbernstein_\w+", target["expr"])
        }

        assert queried_names
        assert queried_names <= sample_names

    def test_save_dashboard(self, tmp_path: Path) -> None:
        """Test saving dashboard to file."""
        output_path = tmp_path / "dashboard.json"

        saved_path = save_dashboard(output_path)

        assert saved_path == output_path
        assert output_path.exists()

        # Verify JSON is valid
        data = json.loads(output_path.read_text())
        assert "dashboard" in data

    def test_dashboard_time_range(self) -> None:
        """Test dashboard default time range."""
        dashboard = generate_grafana_dashboard()

        time_config = dashboard["dashboard"]["time"]
        assert time_config["from"] == "now-6h"
        assert time_config["to"] == "now"

    def test_dashboard_refresh(self) -> None:
        """Test dashboard refresh interval."""
        dashboard = generate_grafana_dashboard()

        assert dashboard["dashboard"]["refresh"] == "30s"

    def test_task_completion_panel(self) -> None:
        """Test task completion panel configuration."""
        dashboard = generate_grafana_dashboard()

        # Find task completion panel
        panel = None
        for p in dashboard["dashboard"]["panels"]:
            if p.get("title") == "Task Completion Rate":
                panel = p
                break

        assert panel is not None
        assert panel["type"] == "timeseries"
        assert [target["expr"] for target in panel["targets"]] == [
            'rate(bernstein_tasks_total{status="done",role="all"}[5m]) * 60',
            'rate(bernstein_tasks_total{status="failed",role="all"}[5m]) * 60',
        ]

    def test_cost_tracking_panel(self) -> None:
        """Test cost tracking panel configuration."""
        dashboard = generate_grafana_dashboard()

        # Find cost panel
        panel = None
        for p in dashboard["dashboard"]["panels"]:
            if "Cost" in p.get("title", ""):
                panel = p
                break

        assert panel is not None
        assert panel["type"] == "timeseries"
        assert panel["targets"][1]["expr"] == 'increase(bernstein_cost_usd_total{adapter="total"}[1h])'
