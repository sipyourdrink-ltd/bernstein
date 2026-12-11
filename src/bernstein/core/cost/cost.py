"""Intelligent cost optimization engine.

Provides:
- EpsilonGreedyBandit: thin facade over ``BanditRouter`` (LinUCB) used for
  legacy callers that still speak the per-(role, model) arm API. The epsilon-
  greedy learning logic itself was retired in ; the class now
  delegates selection, reward recording, and persistence to the canonical
  bandit so cost forecasts and model selection can never disagree.
- ModelCascade: provides cascade config (cheapest viable → escalate on failure)
- Cost projection utilities for ``bernstein cost``

Legacy state at ``.sdd/metrics/bandit_state.json`` is migrated on first
access to the unified router state at ``.sdd/routing/`` and renamed
``bandit_state.json.bak`` so subsequent boots skip the migration.

Cascade order (cheapest → most expensive):
    haiku  →  sonnet  →  opus
"""

from __future__ import annotations

import json
import logging
import math
import operator
import random
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

# Pricing table + per-call pricing live in the dependency-free leaf
# ``model_prices`` so adapters can price a call without importing this
# module (which reaches routing internals); re-exported for existing
# ``from bernstein.core.cost.cost import ...`` call sites.
from bernstein.core.cost.model_prices import (
    MODEL_COSTS_PER_1M_TOKENS as MODEL_COSTS_PER_1M_TOKENS,
)
from bernstein.core.cost.model_prices import (
    MODEL_GEMINI_3_1_PRO as MODEL_GEMINI_3_1_PRO,
)
from bernstein.core.cost.model_prices import (
    MODEL_GPT_5_4 as MODEL_GPT_5_4,
)
from bernstein.core.cost.model_prices import (
    MODEL_GPT_5_5 as MODEL_GPT_5_5,
)
from bernstein.core.cost.model_prices import (
    ModelUsdPer1MTokens as ModelUsdPer1MTokens,
)
from bernstein.core.cost.model_prices import (
    UsagePriceResult as UsagePriceResult,
)
from bernstein.core.cost.model_prices import (
    model_cost_is_known as model_cost_is_known,
)
from bernstein.core.cost.model_prices import (
    model_has_pricing_entry as model_has_pricing_entry,
)
from bernstein.core.cost.model_prices import (
    price_model_usage as price_model_usage,
)
from bernstein.core.models import Complexity, Scope, Task, TaskStatus

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EPSILON: float = 0.1  # 10% explore, 90% exploit
MIN_OBSERVATIONS: int = 5  # arms trusted only after this many samples
QUALITY_THRESHOLD: float = 0.80  # minimum success_rate to consider an arm


def read_tokens_sidecar_totals(sidecar_path: Path) -> tuple[int, int]:
    """Sum cumulative (input, output) tokens from a runner ``.tokens`` sidecar.

    The openai_agents runner appends one ``{"ts", "in", "out"}`` JSON record
    per LLM call to ``.sdd/runtime/<session_id>.tokens`` (bug-13) so that
    token usage survives agent death. This is the SINGLE shared reader for
    that format: the live-cost tick (``Orchestrator._record_live_costs``) and
    any recovery path should both price from this same source of truth, so
    the run ledger's ``spent_usd`` can never diverge from per-task costs.

    Args:
        sidecar_path: Path to the ``.tokens`` sidecar file.

    Returns:
        ``(total_input_tokens, total_output_tokens)`` - ``(0, 0)`` when the
        sidecar is missing, empty, or unreadable (not an error: providers
        other than openai_agents don't write one).
    """
    try:
        raw = sidecar_path.read_text(encoding="utf-8")
    except OSError:
        return 0, 0
    total_in = 0
    total_out = 0
    for line_num, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            total_in += int(rec.get("in", 0) or 0)
            total_out += int(rec.get("out", 0) or 0)
        except (ValueError, TypeError, AttributeError) as exc:
            # Widened beyond json.loads(): this file is RE-READ IN FULL every
            # orchestrator tick, so a well-formed-but-wrong-shape record (not
            # a dict, or "in"/"out" not coercible to int) that raises on the
            # SUBSEQUENT .get()/int() calls would otherwise poison every
            # subsequent tick's cost read for the whole session, not just one
            # call. Skip the bad record and keep summing the rest.
            logger.debug(
                "Skipping malformed .tokens sidecar record at %s:%d: %s - line=%s",
                sidecar_path,
                line_num,
                exc,
                line[:500],
            )
            continue
    return total_in, total_out


def read_tokens_sidecar_reported_cost_usd(sidecar_path: Path) -> float | None:
    """Sum the ``cost_usd`` an agent put on its ``.tokens`` sidecar records.

    A record is ``{"ts", "in", "out"}``. An agent that knows what its own usage
    cost may add ``"cost_usd"`` to it; the zero-key mock adapter does, at
    illustrative rates, so the agent list can show a figure for a run that
    called no model. The run ledger never reads the field: it prices the tokens
    from the model (see :func:`read_tokens_sidecar_totals`), so a simulated
    figure cannot reach a budget.

    Args:
        sidecar_path: Path to the ``.tokens`` sidecar file.

    Returns:
        The sum of the reported costs, or ``None`` when no record reports one
        (the usual case: the cost is then priced from the tokens and the model).
    """
    try:
        raw = sidecar_path.read_text(encoding="utf-8")
    except OSError:
        return None
    reported: float | None = None
    for line in raw.splitlines():
        try:
            cost = json.loads(line).get("cost_usd")
        except (ValueError, AttributeError):
            continue
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
            reported = (reported or 0.0) + float(cost)
    return reported


# Approximate cost per 1k tokens (input+output blended average), USD.
# Updated 2026-03-28 from official API pricing pages.
# Used only as a tiebreaker when multiple arms meet the quality threshold.
_MODEL_COST_USD_PER_1K: dict[str, float] = {
    # Claude (Anthropic) - per 1M tokens: Opus $5/$25, Sonnet $3/$15, Haiku $1/$5
    "haiku": 0.003,  # ($1 + $5) / 2 / 1000
    "sonnet": 0.009,  # ($3 + $15) / 2 / 1000
    "opus": 0.015,  # ($5 + $25) / 2 / 1000
    # OpenAI - per 1M tokens: GPT-5.4 $2.50/$15, o3 $2/$8, o4-mini $1.10/$4.40.
    # _model_cost() uses substring matching, so more-specific keys (mini
    # variants, o4-mini) must come *before* the shorter stems they share
    # a prefix with.  Without this ordering, "gpt-5-mini" would hit the
    # "gpt-5" row and inherit its higher blended cost.
    # GPT-5.5 family - substring matching ordering: mini before stem.
    "gpt-5.5-mini": 0.0018,  # ($0.60 + $3.00) / 2 / 1000
    MODEL_GPT_5_5: 0.00725,  # ($2.50 + $12.00) / 2 / 1000
    "gpt-5.4-mini": 0.002625,  # ($0.75 + $4.50) / 2 / 1000
    MODEL_GPT_5_4: 0.00875,  # ($2.50 + $15) / 2 / 1000
    # OpenAI Agents SDK v2 launch SKUs (oai-001).  "gpt-5-mini" MUST
    # precede "gpt-5" for the substring match to land on the cheaper row.
    "gpt-5-mini": 0.0015,  # ($0.50 + $2.50) / 2 / 1000
    "gpt-5": 0.00875,  # ($2.50 + $15) / 2 / 1000
    "o4-mini": 0.00275,  # ($1.10 + $4.40) / 2 / 1000
    "o4": 0.0075,  # ($3 + $12) / 2 / 1000
    "o3": 0.005,  # ($2 + $8) / 2 / 1000
    # Gemini (Google) - per 1M tokens: 3-pro ~$3/$15, 3.1-pro $0.50/$3, 3-flash $0.15/$1
    "gemini-3": 0.009,  # ($3 + $15) / 2 / 1000
    MODEL_GEMINI_3_1_PRO: 0.00175,  # ($0.50 + $3.00) / 2 / 1000
    "gemini-3-flash": 0.000575,  # ($0.15 + $1.00) / 2 / 1000
    # Qwen - open-weight, very cheap via API
    "qwen3-coder": 0.00056,  # ($0.22 + $0.90) / 2 / 1000
    "qwen-max": 0.001,
    "qwen-plus": 0.0005,
    "qwen-turbo": 0.0002,
    # DeepSeek V4 family - FEAT deepseek-v4-flash-eu.  Self-hosted runs
    # against vLLM/Ollama drop the marginal cost to electricity; these
    # blended figures reflect the hosted ``deepseek.com`` API prices and
    # are used as the opportunity-cost reference.  ``deepseek-v4-flash``
    # appears before ``deepseek-v4-pro`` so the narrower SKU wins on
    # left-to-right substring iteration in :func:`_model_cost`.
    "deepseek-v4-flash": 0.00097,  # ($1.74 + $0.20) / 2 / 1000
    "deepseek-v4-pro": 0.003,  # ($4.50 + $1.50) / 2 / 1000
}

# Cascade order - sonnet first (haiku removed: on Max plan sonnet is
# unlimited and produces much better results)
CASCADE: list[str] = ["sonnet", "opus"]

# Additional cheap, provably-adequate arms the bandit may explore once it
# has been given priors. Kept outside :data:`CASCADE` to preserve
# the cheapest-first ordering used by :func:`get_cascade_model`. Callers that
# want to let the bandit explore beyond the cascade should request
# :func:`get_all_bandit_arms` when building the candidate list.
_EXTRA_BANDIT_ARMS: tuple[str, ...] = (
    "gemini-3-flash",
    "qwen3-coder",
)


def get_all_bandit_arms() -> list[str]:
    """Return :data:`CASCADE` unioned with cheap exploratory arms.

    Cheap models declared in :data:`MODEL_COSTS_PER_1M_TOKENS` (e.g.
    ``gemini-3-flash``, ``qwen3-coder``) are auto-included so the bandit
    can explore them. They cannot win greedily on cold-start because
    :attr:`BanditArm.success_rate` returns a pessimistic ``0.5`` (below
    :data:`QUALITY_THRESHOLD`) when there are no observations; they earn
    their way in either through explicit exploration or through priors
    seeded via :meth:`EpsilonGreedyBandit.seed_arm`.

    Returns:
        Ordered arm list, cascade members first.
    """
    seen: set[str] = set()
    arms: list[str] = []
    for model in CASCADE.copy() + list(_EXTRA_BANDIT_ARMS):
        if model in seen:
            continue
        if model not in _MODEL_COST_USD_PER_1K:
            # Skip arms without pricing data - we'd have no rational way to
            # compare them against the cascade during exploitation.
            continue
        seen.add(model)
        arms.append(model)
    return arms


def _model_cost(model: str) -> float:
    """Rough cost per 1k tokens for a model name."""
    from bernstein.core.cost.model_prices import is_free_route

    if is_free_route(model):
        return 0.0
    model_lower = model.lower()
    for key, cost in _MODEL_COST_USD_PER_1K.items():
        if key in model_lower:
            return cost
    return 0.005  # safe unknown default


# ---------------------------------------------------------------------------
# Bandit state
# ---------------------------------------------------------------------------


@dataclass
class BanditArm:
    """Single (role, model) arm tracked by the bandit."""

    role: str
    model: str
    observations: int = 0
    successes: int = 0
    total_cost_usd: float = 0.0
    total_latency_s: float = 0.0

    @property
    def success_rate(self) -> float:
        if self.observations == 0:
            # Pessimistic cold-start: a never-observed arm should
            # not greedily win selection just because its nominal price is
            # low. Returning 0.5 keeps it below ``QUALITY_THRESHOLD`` (0.8)
            # so new arms must earn their way in through explicit
            # exploration or priors seeded via :meth:`EpsilonGreedyBandit.seed_arm`.
            return 0.5
        return self.successes / self.observations

    @property
    def avg_cost_usd(self) -> float:
        if self.observations == 0:
            return _model_cost(self.model) * 100  # rough estimate
        return self.total_cost_usd / self.observations

    @property
    def avg_latency_s(self) -> float:
        if self.observations == 0:
            return 0.0
        return self.total_latency_s / self.observations

    def record(self, success: bool, cost_usd: float = 0.0, latency_s: float = 0.0) -> None:
        self.observations += 1
        if success:
            self.successes += 1
        self.total_cost_usd += cost_usd
        self.total_latency_s += latency_s

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "model": self.model,
            "observations": self.observations,
            "successes": self.successes,
            "total_cost_usd": self.total_cost_usd,
            "total_latency_s": self.total_latency_s,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> BanditArm:
        return cls(
            role=d["role"],
            model=d["model"],
            observations=d.get("observations", 0),
            successes=d.get("successes", 0),
            total_cost_usd=d.get("total_cost_usd", 0.0),
            total_latency_s=d.get("total_latency_s", 0.0),
        )


def _resolve_routing_dir(metrics_dir: Path) -> Path:
    """Return the canonical routing directory for a given ``metrics_dir``.

    The legacy bandit lived in ``.sdd/metrics/``; the unified LinUCB router
    persists to its sibling ``.sdd/routing/``. When callers pass the legacy
    ``.sdd/metrics`` dir (cascade_router, model_recommender, predict_task_cost)
    we transparently redirect to ``.sdd/routing``. A caller already pointing
    at a ``routing/`` dir is passed through. Any other custom path is used
    as-is so tests and tools supplying ad-hoc directories keep working.

    Args:
        metrics_dir: Path to either ``.sdd/metrics``, ``.sdd/routing``, or
            a custom dir (e.g. a pytest tmp_path).

    Returns:
        Path to the canonical routing directory.
    """
    if metrics_dir.name == "routing":
        return metrics_dir
    if metrics_dir.name == "metrics":
        return metrics_dir.parent / "routing"
    return metrics_dir


def _migrate_legacy_bandit_state(metrics_dir: Path, routing_dir: Path) -> list[BanditArm]:
    """Read legacy epsilon-greedy state and rename it to ``.bak``.

    Idempotent: if the legacy file is missing, returns an empty list. If the
    routing policy already exists, migration is skipped entirely (the new
    bandit has already taken over). On successful parse, the legacy file is
    renamed ``bandit_state.json.bak`` so subsequent boots no longer re-seed
    the LinUCB matrices from stale data.

    Args:
        metrics_dir: Legacy ``.sdd/metrics`` directory.
        routing_dir: Unified ``.sdd/routing`` directory.

    Returns:
        List of ``BanditArm`` entries recovered from the legacy file.
    """
    legacy_path = metrics_dir / "bandit_state.json"
    policy_path = routing_dir / "policy.json"
    if not legacy_path.exists() or policy_path.exists():
        return []
    try:
        raw = json.loads(legacy_path.read_text())
        arms: list[BanditArm] = []
        for arm_dict in raw.get("arms", []) if isinstance(raw, dict) else []:
            try:
                arms.append(BanditArm.from_dict(arm_dict))
            except Exception as exc:
                logger.debug("Skipping malformed legacy arm entry: %s", exc)
        logger.info(
            "migrated %d legacy bandit arms from %s → %s",
            len(arms),
            legacy_path,
            routing_dir,
        )
        backup = legacy_path.with_suffix(".json.bak")
        try:
            legacy_path.rename(backup)
        except OSError as exc:
            logger.warning("Could not rename legacy bandit file %s → %s: %s", legacy_path, backup, exc)
        return arms
    except Exception as exc:
        logger.warning("Legacy bandit migration failed for %s: %s", legacy_path, exc)
        return []


class EpsilonGreedyBandit:
    """Facade over :class:`BanditRouter` for legacy per-(role, model) callers.

    The epsilon-greedy learning loop was retired in to unify model
    selection and cost forecasting on a single store. This class preserves
    the original API - ``select``, ``record``, ``seed_arm``, ``get_arm``,
    ``summary``, ``save``, ``load`` - but every mutation is now mirrored into
    the canonical ``BanditRouter`` state at ``.sdd/routing/``.

    * ``select(role, candidate_models)`` picks the cheapest arm whose
      observations meet the quality threshold; under-observed arms are still
      treated as viable candidates (same contract as before), but the
      decision is consistent with the LinUCB policy's own notion of arm
      viability because both read from the same observation counters.
    * ``record(...)`` updates the in-memory :class:`BanditArm` AND seeds the
      underlying LinUCB policy with a reward proportional to ``success``,
      so ``BanditRouter.select`` and ``predict_task_cost`` never drift.
    * ``seed_arm(...)`` seeds both the ``BanditArm`` view and the LinUCB
      prior via :meth:`BanditPolicy.seed_arm`.

    Persistence is unified: ``save`` writes the arm tallies alongside the
    LinUCB matrices in ``.sdd/routing/bandit_state.json``, and ``load``
    migrates any leftover ``.sdd/metrics/bandit_state.json`` on first access.
    """

    STATE_FILE = "bandit_state.json"
    _OBSERVATION_KEY = "observation_arms"

    def __init__(
        self,
        epsilon: float = EPSILON,
        min_observations: int = MIN_OBSERVATIONS,
        quality_threshold: float = QUALITY_THRESHOLD,
    ) -> None:
        self.epsilon = epsilon
        self.min_observations = min_observations
        self.quality_threshold = quality_threshold
        # key: (role, model) → BanditArm
        self._arms: dict[tuple[str, str], BanditArm] = {}
        # Canonical routing dir set by ``load`` (or on first ``save``). When
        # the facade is constructed without an explicit dir we skip the
        # BanditRouter bridge and behave as an in-memory shim only.
        self._routing_dir: Path | None = None
        # Router stays lazily-instantiated: tests that only exercise the
        # in-memory API (``bandit = EpsilonGreedyBandit()``) never touch
        # the filesystem.
        self._router_cache: Any | None = None

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    @classmethod
    def load(cls, metrics_dir: Path) -> EpsilonGreedyBandit:
        """Load bandit state from disk, returning a fresh instance on error.

        Also runs the migration: if a legacy
        ``.sdd/metrics/bandit_state.json`` exists while no unified
        ``.sdd/routing/policy.json`` is present yet, its observations are
        copied into the in-memory arms and the LinUCB policy is seeded with
        the same success rates so cost forecasts and the router start from
        identical priors.
        """
        bandit = cls()
        routing_dir = _resolve_routing_dir(metrics_dir)
        bandit._routing_dir = routing_dir

        # Step 1: migrate legacy state if present (one-shot, idempotent).
        legacy_arms = _migrate_legacy_bandit_state(metrics_dir, routing_dir)
        for arm in legacy_arms:
            bandit._arms[(arm.role, arm.model)] = arm

        # Step 2: load canonical observation tallies from routing state.
        state_path = routing_dir / cls.STATE_FILE
        if state_path.exists():
            try:
                data = json.loads(state_path.read_text())
                for arm_dict in data.get(cls._OBSERVATION_KEY, []) or []:
                    try:
                        arm = BanditArm.from_dict(arm_dict)
                        bandit._arms[(arm.role, arm.model)] = arm
                    except Exception as exc:
                        logger.debug("Skipping malformed observation arm: %s", exc)
            except Exception as exc:
                logger.warning("Could not load unified bandit state from %s: %s", state_path, exc)

        # Step 3: propagate legacy arms into the LinUCB policy and persist
        # the unified observation store so subsequent boots skip migration.
        if legacy_arms:
            router = bandit._router()
            if router is not None:
                for arm in legacy_arms:
                    if arm.observations <= 0:
                        continue
                    router.seed_arm(
                        role=arm.role,
                        model=arm.model,
                        success_rate=arm.success_rate,
                        virtual_observations=arm.observations,
                    )
                router.save()
            # Also persist observation arms to the unified state file so the
            # BanditArm view survives restart without re-reading ``.bak``.
            bandit.save(metrics_dir)

        return bandit

    def save(self, metrics_dir: Path) -> None:
        """Persist bandit state to the unified routing directory.

        Writes both the observation arm tally (used by cost forecasts) and
        the LinUCB matrices (used by the router) to ``.sdd/routing/``, so a
        single read can reconstruct either view.
        """
        routing_dir = _resolve_routing_dir(metrics_dir)
        self._routing_dir = routing_dir
        state_path = routing_dir / self.STATE_FILE
        try:
            routing_dir.mkdir(parents=True, exist_ok=True)
            # Merge with any existing router state so we don't clobber keys
            # owned by BanditRouter (selection_counts, effort_bandit, etc.).
            existing: dict[str, Any] = {}
            if state_path.exists():
                try:
                    loaded = json.loads(state_path.read_text())
                    if isinstance(loaded, dict):
                        existing = loaded
                except Exception as exc:
                    logger.debug("Could not merge existing bandit state: %s", exc)
            existing[self._OBSERVATION_KEY] = [arm.to_dict() for arm in self._arms.values()]
            state_path.write_text(json.dumps(existing, indent=2))
        except Exception as exc:
            logger.warning("Could not save bandit state to %s: %s", state_path, exc)

        # Also flush the LinUCB side so the router sees the observations.
        router = self._router()
        if router is not None:
            router.save()

    # ------------------------------------------------------------------
    # Core API
    # ------------------------------------------------------------------

    def select(self, role: str, candidate_models: list[str] | None = None) -> str:
        """Select a model for a given role.

        Mirrors the original epsilon-greedy semantics (cheapest viable arm
        that meets the quality threshold; unobserved arms count as viable)
        so downstream behaviour is unchanged.

        Args:
            role: Task role (e.g. "backend", "qa").
            candidate_models: If provided, restrict selection to these
                models. Defaults to the full CASCADE list.

        Returns:
            Model name string (e.g. "haiku", "sonnet", "opus").
        """
        models = candidate_models or CASCADE.copy()

        # Exploration: random choice with probability epsilon
        # S311: not security-sensitive - bandit exploration, not cryptography.
        if random.random() < self.epsilon:  # NOSONAR - non-crypto RNG for bandit exploration
            chosen = random.choice(models)  # NOSONAR
            logger.debug("Bandit[%s]: explore → %s", role, chosen)
            return chosen

        # Exploitation: pick cheapest arm that meets the quality threshold.
        #
        # Cold-start policy: a truly unseen arm (observations==0)
        # has a pessimistic ``success_rate`` of 0.5, which sits below
        # ``QUALITY_THRESHOLD``. That prevents new cheap arms (e.g. freshly
        # added ``gemini-3-flash`` / ``qwen3-coder``) from greedily winning
        # selection with zero evidence. Arms seeded via :meth:`seed_arm`
        # carry ``virtual_observations`` and a non-optimistic prior, so they
        # compete on their seeded success rate instead of the optimistic
        # 1.0 fallback that previously masked bad defaults.
        qualifying: list[tuple[str, float]] = []  # (model, avg_cost)
        for model in models:
            arm = self._arms.get((role, model))
            if arm is None:
                # Never seen - treat as a pessimistic 0-observation arm so
                # it only wins via explicit exploration, not greedy price.
                continue
            if arm.success_rate >= self.quality_threshold:
                # Under-observed arms that meet the threshold (e.g. seeded
                # priors) compete at nominal per-token cost so we don't over-
                # trust a tiny sample's observed ``avg_cost_usd``.
                cost = arm.avg_cost_usd if arm.observations >= self.min_observations else _model_cost(arm.model)
                qualifying.append((model, cost))

        if not qualifying:
            # All arms are under-performing or unseen - fall back to the
            # cheapest model to keep trying (cascade will escalate on
            # actual failures, and epsilon-exploration will keep probing
            # new arms).
            fallback = min(models, key=_model_cost)
            logger.debug("Bandit[%s]: no qualifying arms, fallback → %s", role, fallback)
            return fallback

        chosen = min(qualifying, key=operator.itemgetter(1))[0]
        logger.debug("Bandit[%s]: exploit → %s (cost=%.5f)", role, chosen, dict(qualifying)[chosen])
        return chosen

    def seed_arm(
        self,
        role: str,
        model: str,
        success_rate: float,
        virtual_observations: int = 5,
    ) -> None:
        """Seed an arm with prior knowledge from effectiveness data.

        Updates both the in-memory :class:`BanditArm` view and the LinUCB
        policy via :meth:`BanditRouter.seed_arm`. If the arm already has
        real observations we leave it alone so live data dominates priors.
        """
        key = (role, model)
        if key in self._arms and self._arms[key].observations > 0:
            logger.debug(
                "Bandit[%s/%s]: skipping seed - arm already has %d real observations",
                role,
                model,
                self._arms[key].observations,
            )
            return
        clamped = max(0.0, min(1.0, success_rate))
        successes = round(clamped * virtual_observations)
        self._arms[key] = BanditArm(
            role=role,
            model=model,
            observations=virtual_observations,
            successes=successes,
        )
        router = self._router()
        if router is not None:
            router.seed_arm(
                role=role,
                model=model,
                success_rate=clamped,
                virtual_observations=virtual_observations,
            )
        logger.debug(
            "Bandit[%s/%s]: seeded with %d/%d virtual observations (rate=%.2f)",
            role,
            model,
            successes,
            virtual_observations,
            clamped,
        )

    def record(
        self,
        role: str,
        model: str,
        success: bool,
        cost_usd: float = 0.0,
        latency_s: float = 0.0,
    ) -> None:
        """Record an observation for a (role, model) arm.

        Updates both the in-memory view AND the LinUCB policy via a
        synthetic bias-only context vector. The LinUCB update uses a reward
        of ``1.0`` on success and ``0.0`` on failure so the router's
        exploit score tracks the observed success rate for this arm.
        """
        key = (role, model)
        if key not in self._arms:
            self._arms[key] = BanditArm(role=role, model=model)
        self._arms[key].record(success=success, cost_usd=cost_usd, latency_s=latency_s)

        router = self._router()
        if router is not None:
            self._mirror_record_to_router(router, role=role, model=model, success=success)

        logger.debug(
            "Bandit[%s/%s]: recorded success=%s, cost=%.5f - arm now: obs=%d, success_rate=%.2f",
            role,
            model,
            success,
            cost_usd,
            self._arms[key].observations,
            self._arms[key].success_rate,
        )

    def summary(self) -> list[dict[str, Any]]:
        """Return a summary of all arm statistics, sorted by role then cost."""
        rows: list[dict[str, Any]] = [
            {
                "role": arm.role,
                "model": arm.model,
                "observations": arm.observations,
                "success_rate": round(arm.success_rate, 3),
                "avg_cost_usd": round(arm.avg_cost_usd, 6),
                "avg_latency_s": round(arm.avg_latency_s, 1),
                "trusted": arm.observations >= self.min_observations,
                "meets_quality": arm.success_rate >= self.quality_threshold,
            }
            for arm in sorted(self._arms.values(), key=lambda a: (a.role, _model_cost(a.model)))
        ]
        return rows

    def get_arm(self, role: str, model: str) -> BanditArm | None:
        """Return the recorded arm state for a role/model pair, if available."""
        return self._arms.get((role, model))

    # ------------------------------------------------------------------
    # Internal bridge to BanditRouter
    # ------------------------------------------------------------------

    def _router(self) -> Any | None:
        """Return the canonical ``BanditRouter`` for this facade, if any.

        Lazy-imported because ``BanditRouter`` now lives in
        ``bernstein.core.routing``; delaying the import avoids
        triggering routing package initialization just to load cost tables.
        """
        if self._routing_dir is None:
            return None
        if self._router_cache is None:
            try:
                from bernstein.core.routing.bandit_router import BanditRouter

                self._router_cache = BanditRouter(policy_dir=self._routing_dir)
            except Exception as exc:
                logger.warning("EpsilonGreedyBandit: could not bind BanditRouter: %s", exc)
                return None
        return self._router_cache

    @staticmethod
    def _mirror_record_to_router(router: Any, *, role: str, model: str, success: bool) -> None:
        """Feed a synthetic bias-only LinUCB update matching this observation.

        Since the legacy ``record()`` API only has ``(role, model)`` and a
        success bit, we cannot reconstruct a full ``TaskContext``. Instead we
        build a ``TaskContext`` with neutral mid-range features so the
        LinUCB update lands predominantly on the bias axis - the same axis
        that :meth:`BanditPolicy.seed_arm` writes to - keeping live updates
        coherent with seeds.
        """
        try:
            from bernstein.core.routing.bandit_router import TaskContext

            router._ensure_loaded()
            if router._policy is None:
                return

            ctx = TaskContext(
                role=role,
                task_type="standard",
                complexity_tier=1,
                scope_tier=1,
                priority_norm=0.5,
                language="other",
                repo_size=0,
                estimated_tokens=0.0,
            )
            router._policy.update(
                arm=model,
                context=ctx,
                reward=1.0 if success else 0.0,
            )
        except Exception as exc:
            logger.debug("EpsilonGreedyBandit: could not mirror record to router: %s", exc)


# ---------------------------------------------------------------------------
# Model cascade
# ---------------------------------------------------------------------------


def get_cascade_model(task: Task, retry_count: int = 0) -> str:
    """Return the appropriate cascade model for a task given its retry count.

    Cascade: haiku (0) → sonnet (1) → opus (2+).
    High-complexity or large-scope tasks skip haiku.
    Manager/architect/security roles skip straight to sonnet or opus.

    Args:
        task: The task to route.
        retry_count: Number of previous failures for this task.

    Returns:
        Model name string.
    """
    # High-stakes roles always start at sonnet or opus
    if (
        task.role in ("manager", "architect", "security")
        or task.complexity == Complexity.HIGH
        or task.scope == Scope.LARGE
        or task.priority == 1
    ):
        cascade = ["sonnet", "opus"]
    else:
        cascade = CASCADE.copy()  # ["haiku", "sonnet", "opus"]

    idx = min(retry_count, len(cascade) - 1)
    return cascade[idx]


# ---------------------------------------------------------------------------
# Cost projection utilities
# ---------------------------------------------------------------------------


def compute_savings_vs_opus(records: list[dict[str, Any]]) -> float:
    """Estimate savings vs a hypothetical all-Opus baseline.

    For each task that completed with a model cheaper than Opus, estimate
    what Opus would have cost and compute the delta.

    Args:
        records: Task metric records from tasks.jsonl.

    Returns:
        Total estimated savings in USD.
    """
    opus_cost_per_1k = _MODEL_COST_USD_PER_1K["opus"]
    savings = 0.0
    for rec in records:
        actual_cost = float(rec.get("cost_usd", 0.0) or 0.0)
        tokens_in = int(rec.get("tokens_prompt", 0) or 0)
        tokens_out = int(rec.get("tokens_completion", 0) or 0)
        total_tokens = tokens_in + tokens_out
        model = (rec.get("model") or "").lower()
        if total_tokens > 0 and "opus" not in model and model != "fast-path":
            opus_estimated = (total_tokens / 1000) * opus_cost_per_1k
            savings += max(opus_estimated - actual_cost, 0.0)
    return savings


def _record_is_completed(rec: dict[str, Any]) -> bool:
    """Return whether a task record counts as a completed task.

    Reconciles with ``bernstein cost``'s ``_count_task_status`` so the manual-
    savings figure and the ``Tasks: N completed`` line are computed from the
    same completion-aware view (issue #2797): an explicit ``status`` wins, and
    only when no status was recorded does a nonzero ``cost_usd`` stand in as
    "this task did real work". A free-route run that recorded neither a
    ``done`` status nor any spend is therefore not counted, so no savings
    figure is claimed for ``0`` completed tasks.
    """
    status = str(rec.get("status", "") or "").strip().lower()
    if status:
        return status == "done"
    return float(rec.get("cost_usd", 0.0) or 0.0) > 0.0


def compute_savings_vs_manual(records: list[dict[str, Any]], hourly_rate: float = 100.0) -> dict[str, float]:
    """Estimate savings vs manual coding.

    Calculates: estimated_manual_hours * hourly_rate - api_cost. Manual hours
    are summed only over completed task records (see
    :func:`_record_is_completed`) so the savings figure reconciles with the
    completed-task count instead of claiming hours for tasks that never
    completed.

    Args:
        records: Task metric records from tasks.jsonl.
        hourly_rate: Hourly rate for manual coding in USD.

    Returns:
        Dict with manual_hours, manual_cost_usd, api_cost_usd, and savings_usd.
    """
    manual_hours = 0.0
    api_cost = 0.0
    for rec in records:
        api_cost += float(rec.get("cost_usd", 0.0) or 0.0)
        if not _record_is_completed(rec):
            continue
        # Check if explicitly recorded, otherwise estimate based on scope
        recorded_hours = float(rec.get("estimated_manual_hours", 0.0) or 0.0)
        if recorded_hours <= 0:
            scope = str(rec.get("scope", "medium")).lower()
            if scope == "small":
                recorded_hours = 0.5  # 30 mins
            elif scope == "large":
                recorded_hours = 4.0  # 4 hours
            else:
                recorded_hours = 1.5  # 1.5 hours
        manual_hours += recorded_hours

    manual_cost = manual_hours * hourly_rate
    savings = max(0.0, manual_cost - api_cost)
    return {
        "manual_hours": round(manual_hours, 1),
        "manual_cost_usd": round(manual_cost, 2),
        "api_cost_usd": round(api_cost, 4),
        "savings_usd": round(savings, 2),
    }


def compute_daily_cost(records: list[dict[str, Any]], days: int = 7) -> list[dict[str, Any]]:
    """Compute per-day cost totals for the last N days.

    Args:
        records: Task metric records.
        days: Number of days to include.

    Returns:
        List of dicts with ``date`` (YYYY-MM-DD) and ``cost_usd``, sorted ascending.
    """
    cutoff = time.time() - days * 86400
    daily: dict[str, float] = {}
    for rec in records:
        ts = rec.get("timestamp", 0.0)
        if ts < cutoff:
            continue
        cost = float(rec.get("cost_usd", 0.0) or 0.0)
        date_str = time.strftime("%Y-%m-%d", time.localtime(ts))
        daily[date_str] = daily.get(date_str, 0.0) + cost
    return [{"date": d, "cost_usd": round(c, 6)} for d, c in sorted(daily.items())]


def project_monthly_cost(records: list[dict[str, Any]], window_days: int = 7) -> float:
    """Project monthly cost based on recent daily spend.

    Args:
        records: All task metric records.
        window_days: Number of recent days to base projection on.

    Returns:
        Projected 30-day cost in USD.
    """
    daily = compute_daily_cost(records, days=window_days)
    if not daily:
        return 0.0
    avg_daily = sum(d["cost_usd"] for d in daily) / len(daily)
    return avg_daily * 30


def estimate_run_cost(task_count: int, model: str = "sonnet") -> tuple[float, float]:
    """Estimate cost range for a planned run before spending anything.

    Uses average token consumption per task (roughly 50k-150k tokens) and
    the model's per-1k-token pricing to produce a low-high range.

    Args:
        task_count: Number of tasks to be spawned.
        model: Default model name (e.g. "sonnet", "opus", "haiku").

    Returns:
        Tuple of (low_estimate_usd, high_estimate_usd).
    """
    cost_per_1k = _model_cost(model)
    # Conservative range: 50k tokens (small task) to 150k tokens (large task)
    low_tokens_per_task = 50
    high_tokens_per_task = 150
    low = task_count * low_tokens_per_task * cost_per_1k
    high = task_count * high_tokens_per_task * cost_per_1k
    return (round(low, 2), round(high, 2))


@dataclass(frozen=True)
class PlannedRoleForecast:
    """Estimated remaining spend for one task role."""

    role: str
    task_count: int
    estimated_cost_usd: float


@dataclass(frozen=True)
class PlannedBacklogForecast:
    """Forecasted spend for active backlog tasks."""

    task_count: int
    current_spend_usd: float
    estimated_remaining_cost_usd: float
    projected_total_cost_usd: float
    avg_estimated_cost_per_task_usd: float
    budget_usd: float
    within_budget: bool
    confidence_level: str
    per_role: list[PlannedRoleForecast]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the forecast into a JSON-safe mapping."""
        return {
            "task_count": self.task_count,
            "current_spend_usd": round(self.current_spend_usd, 4),
            "estimated_remaining_cost_usd": round(self.estimated_remaining_cost_usd, 4),
            "projected_total_cost_usd": round(self.projected_total_cost_usd, 4),
            "avg_estimated_cost_per_task_usd": round(self.avg_estimated_cost_per_task_usd, 4),
            "budget_usd": round(self.budget_usd, 4),
            "within_budget": self.within_budget,
            "confidence_level": self.confidence_level,
            "per_role": [
                {
                    "role": item.role,
                    "task_count": item.task_count,
                    "estimated_cost_usd": round(item.estimated_cost_usd, 4),
                }
                for item in self.per_role
            ],
        }


_FORECASTABLE_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.PLANNED,
        TaskStatus.OPEN,
        TaskStatus.CLAIMED,
        TaskStatus.IN_PROGRESS,
        TaskStatus.BLOCKED,
        TaskStatus.WAITING_FOR_SUBTASKS,
        TaskStatus.PENDING_APPROVAL,
        TaskStatus.ORPHANED,
    }
)


def forecast_planned_backlog(
    tasks: list[Task],
    *,
    metrics_dir: Path | None = None,
    current_spend_usd: float = 0.0,
    budget_usd: float = 0.0,
) -> PlannedBacklogForecast:
    """Estimate remaining and projected spend for non-terminal backlog tasks."""
    planned_tasks = [task for task in tasks if task.status in _FORECASTABLE_STATUSES]
    role_rollup: dict[str, dict[str, float]] = {}
    estimated_remaining_cost = 0.0

    for task in planned_tasks:
        estimated_cost = predict_task_cost(task, metrics_dir=metrics_dir)
        estimated_remaining_cost += estimated_cost
        role_data = role_rollup.setdefault(task.role, {"task_count": 0.0, "estimated_cost_usd": 0.0})
        role_data["task_count"] += 1
        role_data["estimated_cost_usd"] += estimated_cost

    projected_total = current_spend_usd + estimated_remaining_cost
    avg_cost = estimated_remaining_cost / len(planned_tasks) if planned_tasks else 0.0

    has_history = bool(
        metrics_dir
        and metrics_dir.exists()
        and (any(metrics_dir.glob("api_usage_*.jsonl")) or any(metrics_dir.glob("api_usage_*.jsonl.*")))
    )
    if len(planned_tasks) >= 10 and has_history:
        confidence_level = "high"
    elif len(planned_tasks) >= 3:
        confidence_level = "medium" if has_history else "low"
    else:
        confidence_level = "low"

    per_role = [
        PlannedRoleForecast(
            role=role,
            task_count=int(values["task_count"]),
            estimated_cost_usd=values["estimated_cost_usd"],
        )
        for role, values in sorted(role_rollup.items())
    ]

    return PlannedBacklogForecast(
        task_count=len(planned_tasks),
        current_spend_usd=current_spend_usd,
        estimated_remaining_cost_usd=estimated_remaining_cost,
        projected_total_cost_usd=projected_total,
        avg_estimated_cost_per_task_usd=avg_cost,
        budget_usd=budget_usd,
        within_budget=True if budget_usd <= 0 else projected_total <= budget_usd,
        confidence_level=confidence_level,
        per_role=per_role,
    )


def predict_task_cost(task: Task, metrics_dir: Path | None = None) -> float:
    """Predict the USD cost of a task before execution.

    Uses task scope and complexity to estimate token usage, then applies
    model-specific pricing.  If metrics_dir is provided, uses historical
    averages for the task's role to refine the prediction.

    Args:
        task: The task to estimate.
        metrics_dir: Optional path to .sdd/metrics for historical data.

    Returns:
        Estimated cost in USD.
    """
    model = task.model or get_cascade_model(task)
    cost_per_1k = _model_cost(model)

    # Base token estimates by scope (in 1k tokens)
    # small: 10k, medium: 50k, large: 150k
    scope_map = {Scope.SMALL: 10, Scope.MEDIUM: 50, Scope.LARGE: 150}
    base_tokens = scope_map.get(task.scope, 50)

    # Complexity multiplier
    # low: 0.8x, medium: 1.0x, high: 2.0x
    complexity_map = {Complexity.LOW: 0.8, Complexity.MEDIUM: 1.0, Complexity.HIGH: 2.0}
    multiplier = complexity_map.get(task.complexity, 1.0)

    estimated_tokens = base_tokens * multiplier

    # Refine with historical data if available
    if metrics_dir and metrics_dir.exists():
        bandit = EpsilonGreedyBandit.load(metrics_dir)
        arm = bandit.get_arm(task.role, model)
        if arm and arm.observations >= MIN_OBSERVATIONS:
            # Use weighted average of heuristic and historical data
            # (Heuristic weight decreases as observations increase)
            weight = 1.0 / (1.0 + arm.observations / 10.0)
            hist_tokens = (arm.avg_cost_usd / cost_per_1k) if cost_per_1k > 0 else base_tokens
            estimated_tokens = (weight * estimated_tokens) + ((1 - weight) * hist_tokens)

    return round(estimated_tokens * cost_per_1k, 4)


# ---------------------------------------------------------------------------
# Per-model cache read/write pricing tiers (T569)
# ---------------------------------------------------------------------------


@dataclass
class CachePricingTier:
    """Pricing tier for cache read/write operations."""

    model: str
    provider: str
    cache_read_usd_per_1m: float  # USD per 1 million cache read tokens
    cache_write_usd_per_1m: float  # USD per 1 million cache write tokens
    standard_read_usd_per_1m: float  # USD per 1 million standard read tokens
    standard_write_usd_per_1m: float  # USD per 1 million standard write tokens
    savings_percentage: float = 0.0  # Percentage savings vs standard pricing
    metadata: dict[str, Any] = field(default_factory=dict)


class CachePricingRegistry:
    """Registry for per-model cache read/write pricing tiers."""

    def __init__(self):
        self.tiers: dict[str, CachePricingTier] = {}
        self._load_default_tiers()

    def _load_default_tiers(self) -> None:
        """Load default cache pricing tiers for common models."""
        # Anthropic models
        self.register_tier(
            CachePricingTier(
                model="claude-3-5-sonnet",
                provider="anthropic",
                cache_read_usd_per_1m=0.30,
                cache_write_usd_per_1m=0.30,
                standard_read_usd_per_1m=3.00,
                standard_write_usd_per_1m=15.00,
                savings_percentage=0.90,  # 90% savings for cached reads
            )
        )

        self.register_tier(
            CachePricingTier(
                model="claude-3-5-haiku",
                provider="anthropic",
                cache_read_usd_per_1m=0.10,
                cache_write_usd_per_1m=0.10,
                standard_read_usd_per_1m=0.80,
                standard_write_usd_per_1m=3.00,
                savings_percentage=0.875,  # 87.5% savings
            )
        )

        # OpenAI models
        self.register_tier(
            CachePricingTier(
                model=MODEL_GPT_5_4,
                provider="openai",
                cache_read_usd_per_1m=0.25,
                cache_write_usd_per_1m=0.25,
                standard_read_usd_per_1m=2.50,
                standard_write_usd_per_1m=10.00,
                savings_percentage=0.90,  # 90% savings
            )
        )

        # Google models
        self.register_tier(
            CachePricingTier(
                model=MODEL_GEMINI_3_1_PRO,
                provider="google",
                cache_read_usd_per_1m=0.20,
                cache_write_usd_per_1m=0.20,
                standard_read_usd_per_1m=1.25,
                standard_write_usd_per_1m=5.00,
                savings_percentage=0.84,  # 84% savings
            )
        )

    def register_tier(self, tier: CachePricingTier) -> None:
        """Register a cache pricing tier."""
        key = f"{tier.provider}:{tier.model}"
        self.tiers[key] = tier
        logger.info("Registered cache pricing tier: %s", key)

    def get_tier(self, provider: str, model: str) -> CachePricingTier | None:
        """Get cache pricing tier for a provider/model."""
        key = f"{provider}:{model}"
        return self.tiers.get(key)

    def calculate_cache_savings(
        self,
        provider: str,
        model: str,
        tokens: int,
        operation: str = "read",  # "read" or "write"
    ) -> float:
        """Calculate cache savings for a given operation."""
        tier = self.get_tier(provider, model)
        if not tier:
            return 0.0

        if operation == "read":
            standard_cost = (tokens / 1_000_000) * tier.standard_read_usd_per_1m
            cache_cost = (tokens / 1_000_000) * tier.cache_read_usd_per_1m
        else:  # write
            standard_cost = (tokens / 1_000_000) * tier.standard_write_usd_per_1m
            cache_cost = (tokens / 1_000_000) * tier.cache_write_usd_per_1m

        return max(0, standard_cost - cache_cost)

    def get_all_tiers(self) -> list[CachePricingTier]:
        """Get all registered cache pricing tiers."""
        return list(self.tiers.values())


# Global cache pricing registry
_cache_pricing_registry = CachePricingRegistry()


def get_cache_pricing_tier(provider: str, model: str) -> CachePricingTier | None:
    """Get cache pricing tier for a provider/model (T569)."""
    return _cache_pricing_registry.get_tier(provider, model)


def calculate_cache_operation_savings(provider: str, model: str, tokens: int, operation: str = "read") -> float:
    """Calculate savings for a cache operation (T569)."""
    return _cache_pricing_registry.calculate_cache_savings(provider, model, tokens, operation)


def register_cache_pricing_tier(tier: CachePricingTier) -> None:
    """Register a cache pricing tier."""
    _cache_pricing_registry.register_tier(tier)
