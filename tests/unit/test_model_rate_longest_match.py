"""A model variant is priced at its own blended rate, not at its family's.

The blended per-1k tables are matched by substring. "gemini-3-flash" contains
both "gemini-3" and "gemini-3-flash"; the longer key is the right one.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from bernstein.core.models import Complexity, Scope, Task

from bernstein.cli.run_preflight import _resolve_model_and_cli
from bernstein.core.cost.cost import (
    _MODEL_COST_USD_PER_1K,
    EpsilonGreedyBandit,
    _model_cost,
    estimate_run_cost,
)
from bernstein.core.cost.cost_estimation import estimate_spawn_cost
from bernstein.core.cost.predictive_cost_model import (
    _BLENDED_COST_PER_1K,
    PredictiveCostModel,
    TaskFeatures,
)
from bernstein.core.cost.preflight import compute_band
from bernstein.core.cost.rate_cards import MissingRateCardError, lookup_rate_per_1k
from bernstein.core.routing.model_recommender import recommend_models
from bernstein.core.security.plan_approval import create_plan

if TYPE_CHECKING:
    from pathlib import Path


def _task(model: str) -> Task:
    return Task(
        id="t-rate",
        title="Refine docs",
        description="Tidy the wording",
        role="docs",
        scope=Scope.MEDIUM,
        complexity=Complexity.MEDIUM,
        model=model,
    )


def _features(model: str) -> TaskFeatures:
    # A medium/medium task predicts 50k tokens in the heuristic fallback.
    return TaskFeatures(
        role="docs", scope="medium", complexity="medium", model=model, file_count=1, code_complexity=0.5
    )


@pytest.mark.parametrize("key", sorted(_MODEL_COST_USD_PER_1K))
def test_every_shared_table_row_is_reachable(key: str) -> None:
    rate = _MODEL_COST_USD_PER_1K[key]
    for name in (key, f"gateway/{key.upper()}-latest"):
        assert _model_cost(name) == rate
        assert lookup_rate_per_1k(name, strict=True) == rate


@pytest.mark.parametrize("key", sorted(_BLENDED_COST_PER_1K))
def test_every_predictive_table_row_is_reachable(key: str) -> None:
    prediction = PredictiveCostModel().predict(_features(f"gateway/{key.upper()}-latest"))
    assert prediction.estimated_cost_usd == pytest.approx(50 * _BLENDED_COST_PER_1K[key])


def test_unknown_models_keep_their_defaults() -> None:
    unknown = "gateway/unlisted-model"
    assert _model_cost(unknown) == 0.0  # no price entry: metered at $0
    assert lookup_rate_per_1k(unknown) == 0.005
    assert PredictiveCostModel().predict(_features(unknown)).estimated_cost_usd == pytest.approx(50 * 0.005)
    with pytest.raises(MissingRateCardError):
        lookup_rate_per_1k(unknown, strict=True)


def test_run_estimate_and_cold_start_band_use_the_variant_rate(tmp_path: Path) -> None:
    # Ten tasks at 50k to 150k tokens each.
    assert estimate_run_cost(10, "google/gemini-3.1-pro") == (0.88, 2.62)
    band = compute_band(
        role="docs", adapter="opencode", model="google/gemini-3.1-pro", task_count=10, metrics_dir=tmp_path
    )
    assert band.cold_start
    assert (band.p50, band.p90) == pytest.approx((0.875, 2.625), abs=0.01)


def test_plan_estimate_uses_the_variant_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("_ROLE_MODEL_OVERRIDES", {}), ("_ROLE_CLI_OVERRIDES", {}), ("_DEFAULT_CLI", None)):
        monkeypatch.setattr(f"bernstein.core.security.plan_approval.{name}", value)
    estimate = create_plan("Tidy docs", [_task("google/gemini-3-flash")]).task_estimates[0]
    assert estimate.estimated_cost_usd == pytest.approx(estimate.estimated_tokens / 1000 * 0.000575)


def test_preflight_estimates_the_role_that_really_costs_most(tmp_path: Path) -> None:
    seed = tmp_path / "bernstein.yaml"
    seed.write_text(
        'goal: "ship"\n'
        "model: haiku\n"
        "role_model_policy:\n"
        "  docs: {cli: opencode, model: google/gemini-3-flash}\n"
        "  backend: {cli: claude, model: haiku}\n",
        encoding="utf-8",
    )
    model, cli, _role = _resolve_model_and_cli(str(seed), None)
    assert (model, cli) == ("haiku", "claude")


def test_bandit_exploits_the_cheaper_variant() -> None:
    bandit = EpsilonGreedyBandit(epsilon=0.0)
    for model in ("haiku", "gemini-3-flash"):
        bandit.seed_arm("docs", model, success_rate=1.0, virtual_observations=1)
    assert bandit.select("docs", ["haiku", "gemini-3-flash"]) == "gemini-3-flash"


def test_recommender_offers_the_cheaper_variant() -> None:
    names = {rec.model for rec in recommend_models(_task("sonnet")).recommendations}
    assert "gemini-3.1-pro" in names


def test_history_converts_cost_to_tokens_at_the_variant_rate(tmp_path: Path) -> None:
    # Ten runs that each cost what 50k tokens cost on this model.
    bandit = EpsilonGreedyBandit()
    for _ in range(10):
        bandit.record("docs", "gemini-3-flash", success=True, cost_usd=50 * 0.000575)
    bandit.save(tmp_path)

    estimate = estimate_spawn_cost(_task("gemini-3-flash"), metrics_dir=tmp_path)
    assert estimate.source == "historical"
    assert estimate.estimated_input_tokens + estimate.estimated_output_tokens == pytest.approx(50_000, abs=2)
