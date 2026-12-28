"""Tests for bernstein.core.cost_tracker - per-run cost budget tracker."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from bernstein.core.cost_tracker import (
    BudgetStatus,
    CostTracker,
    TokenUsage,
    estimate_cost,
)

from bernstein.core.cost.model_prices import MODEL_COSTS_PER_1M_TOKENS, price_model_usage

if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# estimate_cost
# ---------------------------------------------------------------------------


class TestEstimateCost:
    @pytest.mark.parametrize("key", MODEL_COSTS_PER_1M_TOKENS)
    def test_tracker_and_runner_use_the_specific_model_row(self, key: str) -> None:
        model = f"gateway/{key.upper()}"
        row = MODEL_COSTS_PER_1M_TOKENS[key]
        expected = (1_000 * row["input"] + 100 * row["output"]) / 1_000_000
        assert price_model_usage(model, 1_000, 100).cost_usd == pytest.approx(expected)
        assert estimate_cost(model, 1_000, 100) == pytest.approx(expected)

    def test_cache_cost_and_savings_use_the_same_variant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(MODEL_COSTS_PER_1M_TOKENS, "fixture", {"input": 8.0, "cache_read": 1.0})
        monkeypatch.setitem(
            MODEL_COSTS_PER_1M_TOKENS, "fixture-mini", {"input": 2.0, "cache_read": 0.0, "cache_write": None}
        )
        tracker = CostTracker("cache")
        tracker.record("a", "t", "fixture-mini", 0, 0, cache_read_tokens=1_000_000, cache_write_tokens=500_000)
        # A zero rate is free. An absent or null tier uses ordinary input pricing.
        assert tracker.spent_usd == pytest.approx(1.0)
        assert tracker.cache_savings_usd() == pytest.approx(2.0)

    def test_specific_sidecar_estimate_survives_late_report_and_restart(self, tmp_path: Path) -> None:
        from bernstein.core.models import AgentSession, ModelConfig

        from bernstein.core.agents.agent_lifecycle import _read_runner_cost_usd

        model = "gpt-5.4-mini"
        session = AgentSession(id="a", role="backend", task_ids=["t"], model_config=ModelConfig(model, "high"))
        runtime = tmp_path / ".sdd" / "runtime"
        runtime.mkdir(parents=True)
        (runtime / "a.tokens").write_text('{"ts": 1, "in": 1000, "out": 100}\n', encoding="utf-8")
        price, tokens_in, tokens_out = _read_runner_cost_usd(tmp_path, session, "t")
        assert price > 0
        tracker = CostTracker("live", budget_usd=price * 1.5)
        args = ("a", "t", model, tokens_in, tokens_out)
        assert tracker.record_cumulative(*args, runner_sidecar=True) == pytest.approx(price)
        assert tracker.record_cumulative(*args, total_cost_usd=price, runner_sidecar=True) == 0
        assert tracker.can_spawn()
        tracker.save(tmp_path / ".sdd")
        restored = CostTracker.load(tmp_path / ".sdd", "live")
        assert restored is not None
        assert restored.record_cumulative(*args, runner_sidecar=True) == 0
        assert restored.spent_usd == pytest.approx(price)
        assert len(restored.usages) == 1

    def test_known_model_sonnet(self) -> None:
        cost = estimate_cost("sonnet", input_tokens=1000, output_tokens=1000)
        # sonnet = $3/$15 per 1M tokens => 0.003 + 0.015 = 0.018
        assert cost == pytest.approx(0.018, abs=1e-6)

    def test_known_model_opus(self) -> None:
        cost = estimate_cost("opus", input_tokens=500, output_tokens=500)
        # opus = $5/$25 per 1M tokens => 0.0025 + 0.0125 = 0.015
        assert cost == pytest.approx(0.015, abs=1e-6)

    def test_known_model_haiku(self) -> None:
        cost = estimate_cost("haiku", input_tokens=10000, output_tokens=0)
        # haiku = $1/$5 per 1M tokens. 10k input = 0.01
        assert cost == pytest.approx(0.01, abs=1e-6)

    def test_unknown_model_uses_fallback(self) -> None:
        cost = estimate_cost("unknown-model-xyz", input_tokens=1000, output_tokens=0)
        # fallback = 0.005 per 1k, 1k tokens => 0.005
        assert cost == pytest.approx(0.005, abs=1e-6)

    def test_zero_tokens(self) -> None:
        cost = estimate_cost("sonnet", input_tokens=0, output_tokens=0)
        assert cost == pytest.approx(0.0)

    def test_case_insensitive(self) -> None:
        cost = estimate_cost("Claude-Sonnet-3.5", input_tokens=1000, output_tokens=0)
        # sonnet input = $3/1M. 1k = 0.003
        assert cost == pytest.approx(0.003, abs=1e-6)


# ---------------------------------------------------------------------------
# TokenUsage
# ---------------------------------------------------------------------------


class TestTokenUsage:
    def test_roundtrip_serialisation(self) -> None:
        usage = TokenUsage(
            input_tokens=100,
            output_tokens=200,
            model="sonnet",
            cost_usd=0.001,
            agent_id="agent-abc",
            task_id="task-1",
            timestamp=1000.0,
        )
        d = usage.to_dict()
        restored = TokenUsage.from_dict(d)
        assert restored.input_tokens == 100
        assert restored.output_tokens == 200
        assert restored.model == "sonnet"
        assert restored.cost_usd == pytest.approx(0.001)
        assert restored.agent_id == "agent-abc"
        assert restored.task_id == "task-1"
        assert restored.timestamp == pytest.approx(1000.0)


# ---------------------------------------------------------------------------
# BudgetStatus
# ---------------------------------------------------------------------------


class TestBudgetStatus:
    def test_to_dict(self) -> None:
        status = BudgetStatus(
            run_id="run-1",
            budget_usd=10.0,
            spent_usd=5.0,
            remaining_usd=5.0,
            percentage_used=0.5,
            should_warn=False,
            should_stop=False,
        )
        d = status.to_dict()
        assert d["run_id"] == "run-1"
        assert d["budget_usd"] == pytest.approx(10.0)
        assert d["spent_usd"] == pytest.approx(5.0)
        assert d["remaining_usd"] == pytest.approx(5.0)
        assert d["percentage_used"] == pytest.approx(0.5)
        assert d["should_warn"] is False
        assert d["should_stop"] is False


# ---------------------------------------------------------------------------
# CostTracker - recording and status
# ---------------------------------------------------------------------------


class TestCostTrackerRecording:
    def test_record_updates_spent(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        tracker.record(
            agent_id="a1",
            task_id="t1",
            model="sonnet",
            input_tokens=1000,
            output_tokens=1000,
        )
        # 1000 in ($3/1M) + 1000 out ($15/1M) = 0.003 + 0.015 = 0.018
        assert tracker.spent_usd == pytest.approx(0.018, abs=1e-6)

    def test_record_with_explicit_cost(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        tracker.record(
            agent_id="a1",
            task_id="t1",
            model="sonnet",
            input_tokens=0,
            output_tokens=0,
            cost_usd=1.50,
        )
        assert tracker.spent_usd == pytest.approx(1.50)

    def test_multiple_records_accumulate(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=1.0)
        tracker.record(agent_id="a2", task_id="t2", model="opus", input_tokens=0, output_tokens=0, cost_usd=2.0)
        assert tracker.spent_usd == pytest.approx(3.0)
        assert len(tracker.usages) == 2

    def test_usages_returns_copy(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=1.0)
        usages = tracker.usages
        usages.clear()  # mutate the copy
        assert len(tracker.usages) == 1  # original unchanged

    def test_record_cumulative_is_delta_safe(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        first = tracker.record_cumulative(
            agent_id="a1",
            task_id="t1",
            model="sonnet",
            total_input_tokens=100,
            total_output_tokens=50,
            total_cost_usd=0.9,
        )
        second = tracker.record_cumulative(
            agent_id="a1",
            task_id="t1",
            model="sonnet",
            total_input_tokens=100,
            total_output_tokens=50,
            total_cost_usd=0.9,
        )
        assert first > 0.0
        assert second == pytest.approx(0.0)
        assert len(tracker.usages) == 1

    def test_spent_helpers_track_agent_and_model(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=0.7)
        tracker.record(agent_id="a2", task_id="t2", model="opus", input_tokens=0, output_tokens=0, cost_usd=0.3)
        assert tracker.spent_for_agent("a1") == pytest.approx(0.7)
        by_model = tracker.spent_by_model()
        assert by_model["sonnet"] == pytest.approx(0.7)
        assert by_model["opus"] == pytest.approx(0.3)

    def test_runner_sidecar_checkpoints_survive_reload_and_separate_sessions_and_task_metrics(
        self, tmp_path: Path
    ) -> None:
        tracker = CostTracker(run_id="runner-account")
        initial = estimate_cost("sonnet", 1000, 200)
        increase = estimate_cost("sonnet", 500, 100)
        assert tracker.record_cumulative(
            "worker-a", "primary", "sonnet", 1000, 200, runner_sidecar=True
        ) == pytest.approx(initial)
        tracker.save(tmp_path)
        restored = CostTracker.load(tmp_path, "runner-account")
        assert restored is not None
        assert restored.record_cumulative("worker-a", "secondary", "unknown", 1000, 200, runner_sidecar=True) == 0
        assert restored.record_cumulative(
            "worker-a", "primary", "sonnet", 1500, 300, total_cost_usd=initial + increase, runner_sidecar=True
        ) == pytest.approx(increase)
        # A second worker owns a distinct physical stream, even for the same task/model.
        assert restored.record_cumulative(
            "worker-b", "primary", "sonnet", 1000, 200, runner_sidecar=True
        ) == pytest.approx(initial)
        # Ordinary cumulative task metrics still receive their original independent key.
        assert restored.record_cumulative("worker-a", "other-task", "sonnet", 500, 100) == pytest.approx(increase)
        restored.save(tmp_path)
        final = CostTracker.load(tmp_path, "runner-account")
        assert final is not None
        assert final.record_cumulative("worker-a", "changed", "unknown", 1500, 300, runner_sidecar=True) == 0
        assert final.record_cumulative("worker-b", "changed", "unknown", 1000, 200, runner_sidecar=True) == 0
        assert final.spent_usd == pytest.approx(2 * initial + 2 * increase)
        assert [(r.input_tokens, r.output_tokens) for r in final.usages] == [
            (1000, 200),
            (500, 100),
            (1000, 200),
            (500, 100),
        ]

    def test_legacy_snapshot_adopts_an_observed_sidecar_on_its_existing_account(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        from bernstein.core.orchestrator import Orchestrator

        tracker = CostTracker(run_id="legacy-account")
        cost = tracker.record_cumulative("worker", "primary", "sonnet", 1000, 200)
        sdd = tmp_path / ".sdd"
        store = tracker.save(sdd)
        assert "runner_sidecar_accounts" not in json.loads(store.read_text())
        restored = CostTracker.load(sdd, "legacy-account")
        assert restored is not None
        session = SimpleNamespace(
            id="worker",
            status="working",
            task_ids=["primary"],
            model_config=SimpleNamespace(model="sonnet"),
            role="backend",
            model_call_id="",
        )
        (sdd / "runtime" / "worker.tokens").write_text('{"in":1000,"out":200}\n')
        orch = SimpleNamespace(
            _workdir=tmp_path,
            _agents={"worker": session},
            _cost_tracker=restored,
            _config=SimpleNamespace(max_cost_per_agent=0),
        )
        # The scheduler sees no new dollars, but its first observation of this
        # old record must survive another process reopening the tracker.
        Orchestrator._record_live_costs(orch)
        final = CostTracker.load(sdd, "legacy-account")
        assert final is not None
        assert final.record_cumulative("worker", "secondary", "unknown", 1000, 200, runner_sidecar=True) == 0
        assert final.spent_usd == pytest.approx(cost)
        assert len(final.usages) == 1


# ---------------------------------------------------------------------------
# CostTracker - unlimited budget
# ---------------------------------------------------------------------------


class TestCostTrackerUnlimited:
    def test_unlimited_budget_never_warns_or_stops(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=0.0)
        for _ in range(100):
            tracker.record(agent_id="a1", task_id="t1", model="opus", input_tokens=0, output_tokens=0, cost_usd=100.0)
        status = tracker.status()
        assert status.should_warn is False
        assert status.should_stop is False
        assert status.remaining_usd == float("inf")
        assert status.percentage_used == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# CostTracker - threshold warnings
# ---------------------------------------------------------------------------


class TestCostTrackerThresholds:
    def test_no_warning_below_80_pct(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        status = tracker.record(
            agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=7.99
        )
        assert status.should_warn is False
        assert status.should_stop is False

    def test_warning_at_80_pct(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        status = tracker.record(
            agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=8.0
        )
        assert status.should_warn is True
        assert status.should_stop is False

    def test_warning_at_95_pct(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        status = tracker.record(
            agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=9.5
        )
        assert status.should_warn is True
        assert status.should_stop is False
        assert status.percentage_used == pytest.approx(0.95)

    def test_hard_stop_at_100_pct(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        status = tracker.record(
            agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=10.0
        )
        assert status.should_stop is True
        assert status.remaining_usd == pytest.approx(0.0)

    def test_hard_stop_over_budget(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        status = tracker.record(
            agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=15.0
        )
        assert status.should_stop is True
        assert status.remaining_usd == pytest.approx(0.0)
        assert status.percentage_used == pytest.approx(1.5)

    def test_custom_thresholds(self) -> None:
        tracker = CostTracker(
            run_id="run-1",
            budget_usd=10.0,
            warn_threshold=0.50,
            critical_threshold=0.70,
            hard_stop_threshold=0.90,
        )
        # At 5.0 / 10.0 = 50% - should warn
        status = tracker.record(
            agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=5.0
        )
        assert status.should_warn is True
        assert status.should_stop is False

        # At 9.0 / 10.0 = 90% - should stop
        status = tracker.record(
            agent_id="a2", task_id="t2", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=4.0
        )
        assert status.should_stop is True


# ---------------------------------------------------------------------------
# CostTracker - logging
# ---------------------------------------------------------------------------


class TestCostTrackerLogging:
    def test_warn_logged_once(self, caplog: pytest.LogCaptureFixture) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        with caplog.at_level("WARNING"):
            tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=8.5)
            tracker.record(agent_id="a2", task_id="t2", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=0.1)
        warn_messages = [r.message for r in caplog.records if "Budget warning" in r.message]
        assert len(warn_messages) == 1

    def test_critical_logged_once(self, caplog: pytest.LogCaptureFixture) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        with caplog.at_level("WARNING"):
            tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=9.5)
            tracker.record(agent_id="a2", task_id="t2", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=0.01)
        critical_messages = [r.message for r in caplog.records if "BUDGET CRITICAL" in r.message]
        assert len(critical_messages) == 1

    def test_hard_stop_logged_every_time(self, caplog: pytest.LogCaptureFixture) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        with caplog.at_level("WARNING"):
            tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=10.0)
            tracker.record(agent_id="a2", task_id="t2", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=1.0)
        exceeded_messages = [r.message for r in caplog.records if "BUDGET EXCEEDED" in r.message]
        assert len(exceeded_messages) == 2

    def test_ledger_update_logs_tokens_sidecar_source(self, caplog: pytest.LogCaptureFixture) -> None:
        """item 31: the ledger_update: mutation line carries the origin marker
        so an alive-exit /complete ingestion is distinguishable from an
        orphan/dead-exit recovery in the logs."""
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        with caplog.at_level("INFO"):
            tracker.record(
                agent_id="a1",
                task_id="t1",
                model="sonnet",
                input_tokens=51_880,
                output_tokens=1_401,
                cost_usd=0.5,
                cost_tags={"tokens_sidecar_source": "alive_exit"},
            )
        ledger_lines = [r.message for r in caplog.records if r.message.startswith("ledger_update:")]
        assert len(ledger_lines) == 1
        assert "tokens_sidecar_source=alive_exit" in ledger_lines[0]

    def test_ledger_update_source_empty_when_untagged(self, caplog: pytest.LogCaptureFixture) -> None:
        """A record with no origin tag (e.g. live-cost tick) logs an empty marker,
        never crashes on the missing tag."""
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        with caplog.at_level("INFO"):
            tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=1, output_tokens=1, cost_usd=0.1)
        ledger_lines = [r.message for r in caplog.records if r.message.startswith("ledger_update:")]
        assert len(ledger_lines) == 1
        assert "tokens_sidecar_source=" in ledger_lines[0]


# ---------------------------------------------------------------------------
# CostTracker - persistence
# ---------------------------------------------------------------------------


class TestCostTrackerPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path) -> None:
        tracker = CostTracker(run_id="test-run", budget_usd=5.0)
        tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=500, output_tokens=500, cost_usd=0.003)
        tracker.record(agent_id="a2", task_id="t2", model="opus", input_tokens=1000, output_tokens=1000, cost_usd=0.03)

        saved_path = tracker.save(tmp_path)
        assert saved_path.exists()

        loaded = CostTracker.load(tmp_path, "test-run")
        assert loaded is not None
        assert loaded.run_id == "test-run"
        assert loaded.budget_usd == pytest.approx(5.0)
        assert loaded.spent_usd == pytest.approx(0.033, abs=1e-6)
        assert len(loaded.usages) == 2

    def test_save_creates_directory(self, tmp_path: Path) -> None:
        tracker = CostTracker(run_id="run-dir-test", budget_usd=1.0)
        saved_path = tracker.save(tmp_path / "nested" / "sdd")
        assert saved_path.exists()
        assert saved_path.parent.name == "costs"

    def test_load_missing_file_returns_none(self, tmp_path: Path) -> None:
        result = CostTracker.load(tmp_path, "nonexistent-run")
        assert result is None

    def test_load_corrupt_file_returns_none(self, tmp_path: Path) -> None:
        costs_dir = tmp_path / "runtime" / "costs"
        costs_dir.mkdir(parents=True)
        (costs_dir / "bad-run.json").write_text("not valid json{{{")
        result = CostTracker.load(tmp_path, "bad-run")
        assert result is None

    def test_persisted_json_structure(self, tmp_path: Path) -> None:
        tracker = CostTracker(run_id="struct-test", budget_usd=10.0)
        tracker.record(agent_id="a1", task_id="t1", model="haiku", input_tokens=100, output_tokens=50, cost_usd=0.001)
        path = tracker.save(tmp_path)
        data = json.loads(path.read_text())
        assert data["run_id"] == "struct-test"
        assert data["budget_usd"] == pytest.approx(10.0)
        assert len(data["usages"]) == 1
        assert data["usages"][0]["agent_id"] == "a1"
        assert data["usages"][0]["model"] == "haiku"

    def test_load_preserves_custom_thresholds(self, tmp_path: Path) -> None:
        tracker = CostTracker(
            run_id="thresh-test",
            budget_usd=5.0,
            warn_threshold=0.50,
            critical_threshold=0.75,
            hard_stop_threshold=0.90,
        )
        tracker.save(tmp_path)
        loaded = CostTracker.load(tmp_path, "thresh-test")
        assert loaded is not None
        assert loaded.warn_threshold == pytest.approx(0.50)
        assert loaded.critical_threshold == pytest.approx(0.75)
        assert loaded.hard_stop_threshold == pytest.approx(0.90)


# ---------------------------------------------------------------------------
# CostTracker - budget status reporting
# ---------------------------------------------------------------------------


class TestCostTrackerBudgetReport:
    def test_fresh_tracker_status(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        status = tracker.status()
        assert status.spent_usd == pytest.approx(0.0)
        assert status.remaining_usd == pytest.approx(10.0)
        assert status.percentage_used == pytest.approx(0.0)
        assert status.should_warn is False
        assert status.should_stop is False

    def test_status_percentage_calculation(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=10.0)
        tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=2.5)
        status = tracker.status()
        assert status.percentage_used == pytest.approx(0.25)
        assert status.remaining_usd == pytest.approx(7.5)

    def test_status_remaining_clamped_to_zero(self) -> None:
        tracker = CostTracker(run_id="run-1", budget_usd=5.0)
        tracker.record(agent_id="a1", task_id="t1", model="sonnet", input_tokens=0, output_tokens=0, cost_usd=8.0)
        status = tracker.status()
        assert status.remaining_usd == pytest.approx(0.0)
        assert status.percentage_used == pytest.approx(1.6)


class TestLoadRejectsUnreadableUsageRows:
    """A run file is replayed row by row, and a bad row is skipped alone.

    ``load()`` used to deserialise every row inside a single guard, so one
    unreadable row discarded the whole file and reported a run that spent
    money as having spent nothing.  It also handed the stored tenant to
    ``TokenUsage.from_dict``, which coerces with ``str()``, so a row whose
    tenant is a number or a boolean was filed under a scope label invented
    from it - visible in the whole-file totals that the orchestrator's own
    budget enforcement reads.
    """

    @staticmethod
    def _write_run(sdd_dir: Path, run_id: str, rows: list[dict[str, object]]) -> None:
        costs_dir = sdd_dir / "runtime" / "costs"
        costs_dir.mkdir(parents=True, exist_ok=True)
        (costs_dir / f"{run_id}.json").write_text(json.dumps({"run_id": run_id, "budget_usd": 100.0, "usages": rows}))

    @staticmethod
    def _row(**overrides: object) -> dict[str, object]:
        row: dict[str, object] = {
            "input_tokens": 10,
            "output_tokens": 5,
            "model": "m",
            "cost_usd": 1.0,
            "agent_id": "a",
            "task_id": "t",
            "tenant_id": "default",
        }
        row.update(overrides)
        return row

    def test_a_malformed_row_does_not_discard_the_whole_file(self, tmp_path: Path) -> None:
        self._write_run(
            tmp_path,
            "run-mixed",
            [self._row(cost_usd=1.5), {"input_tokens": 1}, self._row(cost_usd=2.5)],
        )

        tracker = CostTracker.load(tmp_path, "run-mixed")

        assert tracker is not None
        assert tracker.spent_usd == pytest.approx(4.0)
        assert len(tracker.usages) == 2

    @pytest.mark.parametrize("bad_tenant", [42, 1.5, True, ["default"], {"id": "default"}])
    def test_a_non_string_tenant_is_excluded_from_the_whole_file_total(
        self, tmp_path: Path, bad_tenant: object
    ) -> None:
        """The unscoped load is where a coerced tenant would land in a total.

        A scoped load happens to drop these because the invented label does
        not match the requested scope; the whole-file load has no scope to
        mismatch, so without validation the row's spend is simply counted.
        """
        self._write_run(
            tmp_path,
            "run-bad-tenant",
            [self._row(cost_usd=1.0), self._row(cost_usd=9.0, tenant_id=bad_tenant, agent_id="ghost")],
        )

        tracker = CostTracker.load(tmp_path, "run-bad-tenant")

        assert tracker is not None
        assert tracker.spent_usd == pytest.approx(1.0)
        assert tracker.spent_for_agent("ghost") == pytest.approx(0.0)
        assert [u.agent_id for u in tracker.usages] == ["a"]

    def test_absent_and_blank_tenants_stay_in_the_default_scope(self, tmp_path: Path) -> None:
        """Leniency for rows that predate the field is preserved."""
        rows = [self._row(cost_usd=1.0)]
        rows.append(self._row(cost_usd=2.0, agent_id="blank", tenant_id=""))
        no_key = self._row(cost_usd=4.0, agent_id="absent")
        del no_key["tenant_id"]
        rows.append(no_key)
        self._write_run(tmp_path, "run-lenient", rows)

        tracker = CostTracker.load(tmp_path, "run-lenient", tenant_id="default")

        assert tracker is not None
        assert tracker.spent_usd == pytest.approx(7.0)
