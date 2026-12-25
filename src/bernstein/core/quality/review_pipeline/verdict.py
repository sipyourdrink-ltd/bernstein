"""Aggregation rules for the review pipeline.

A stage produces one :class:`AgentVerdict` per agent; the stage's
:class:`AggregatorConfig` decides how to fold them into a
:class:`StageVerdict`.  The pipeline then folds stage verdicts into a
final :class:`PipelineVerdict`.

Strict-superset rule: a 1-stage / 1-agent pipeline using ``strategy=any``
reproduces today's single-pass cross-model verifier behaviour.

Missing reviews: an agent whose call failed, or whose reply could not be read,
is ``inconclusive``. It stays in the total and is not an approval. A stage or
pipeline that reaches its threshold without it still approves. One that would
have been rejected even with the missing approval is ``request_changes``, as
decided by the reviewers that did answer. Anything in between is
``inconclusive``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Literal

from bernstein.core.quality.review_pipeline.schema import (
    DEFAULT_PASS_THRESHOLD,
    AggregatorConfig,
    AggregatorStrategy,
    ReviewPipeline,
    StageSpec,
)

#: Final verdict literal - matches CrossModelVerdict for drop-in compatibility.
#: ``inconclusive`` means no review took place; it is never an approval.
FinalVerdict = Literal["approve", "request_changes", "inconclusive"]


@dataclass(frozen=True)
class AgentVerdict:
    """Verdict returned by a single agent in a stage.

    Attributes:
        role: Agent role (mirrors :attr:`AgentSpec.role`).
        model: Model identifier the agent ran with.
        verdict: ``approve``, ``request_changes``, or ``inconclusive`` when
            the agent gave no usable review.
        feedback: One-or-two-sentence rationale.
        issues: Specific issues (empty when approved).
        confidence: Self-reported 0.0-1.0 confidence; defaults to 1.0 when
            the underlying reviewer does not return one.
        inconclusive_reason: Reason code for an ``inconclusive`` verdict;
            empty otherwise.
    """

    role: str
    model: str
    verdict: FinalVerdict
    feedback: str = ""
    issues: list[str] = field(default_factory=list[str])
    confidence: float = 1.0
    inconclusive_reason: str = ""


@dataclass(frozen=True)
class StageVerdict:
    """Aggregated verdict for one stage.

    Attributes:
        stage: Stage name.
        verdict: ``approve``, ``request_changes`` or ``inconclusive``.
        approve_count: Number of agents that approved.
        total_count: Total agents in the stage, including those that gave no
            usable review.
        pass_score: Fraction of approval weight, in [0.0, 1.0].
        agents: Per-agent verdicts, in stage spawn order.
        feedback: Short summary of how the verdict was reached.
    """

    stage: str
    verdict: FinalVerdict
    approve_count: int
    total_count: int
    pass_score: float
    agents: list[AgentVerdict]
    feedback: str = ""


@dataclass(frozen=True)
class PipelineVerdict:
    """Final pipeline verdict.

    Attributes:
        verdict: ``approve``, ``request_changes`` or ``inconclusive``.
        feedback: Short pipeline-level summary.
        pass_score: Fraction of stages that passed, in [0.0, 1.0].
        stages: All stage verdicts in execution order.
        block_on_fail: Mirrors :attr:`ReviewPipeline.block_on_fail` - drives
            janitor block-on-fail behaviour.
        unscoped_paths: Changed paths matched by no convention at resolution time.
    """

    verdict: FinalVerdict
    feedback: str
    pass_score: float
    stages: list[StageVerdict]
    block_on_fail: bool = True
    unscoped_paths: tuple[str, ...] = field(default_factory=tuple)

    @property
    def issues(self) -> list[str]:
        """Flattened list of issues across every failing agent."""
        out: list[str] = []
        for stage in self.stages:
            for agent in stage.agents:
                if agent.verdict == "request_changes":
                    for issue in agent.issues:
                        out.append(f"{stage.stage}/{agent.role}: {issue}")
                    if not agent.issues and agent.feedback:
                        out.append(f"{stage.stage}/{agent.role}: {agent.feedback}")
        return out

    @property
    def missing_reviews(self) -> list[str]:
        """One line per agent that gave no usable review, with its reason code."""
        return [
            f"{stage.stage}/{agent.role} ({agent.model}): {agent.inconclusive_reason or 'unknown'}"
            for stage in self.stages
            for agent in stage.agents
            if agent.verdict == "inconclusive"
        ]

    @property
    def reviewer_models(self) -> list[str]:
        """Distinct list of reviewer model identifiers used across the run."""
        seen: list[str] = []
        for stage in self.stages:
            for agent in stage.agents:
                if agent.model and agent.model not in seen:
                    seen.append(agent.model)
        return seen


def _stage_pass_threshold(stage: StageSpec, pipeline: ReviewPipeline) -> float:
    if stage.aggregator.pass_threshold is not None:
        return stage.aggregator.pass_threshold
    if pipeline.pass_threshold is not None:
        return pipeline.pass_threshold
    return DEFAULT_PASS_THRESHOLD


def aggregate_stage(
    stage: StageSpec,
    agent_verdicts: list[AgentVerdict],
    pipeline: ReviewPipeline,
) -> StageVerdict:
    """Fold per-agent verdicts into a single stage verdict.

    Args:
        stage: The stage specification.
        agent_verdicts: One verdict per agent (in spawn order).
        pipeline: The owning pipeline (for default thresholds).

    Returns:
        :class:`StageVerdict`.
    """
    total = len(agent_verdicts)
    approves = sum(1 for v in agent_verdicts if v.verdict == "approve")
    threshold = _stage_pass_threshold(stage, pipeline)
    score, verdict = _apply_strategy(
        stage.aggregator.strategy,
        agent_verdicts,
        stage.aggregator,
        threshold,
    )
    if approves < total and any(v.verdict == "inconclusive" for v in agent_verdicts):
        # Would the stage have passed had the missing reviewers approved?
        _, best_case = _apply_strategy(
            stage.aggregator.strategy,
            [replace(v, verdict="approve") if v.verdict == "inconclusive" else v for v in agent_verdicts],
            stage.aggregator,
            threshold,
        )
        verdict = _with_missing_reviews(verdict, best_case, approvals=approves)
    feedback = _summarise_stage(stage.name, verdict, approves, total, score)
    return StageVerdict(
        stage=stage.name,
        verdict=verdict,
        approve_count=approves,
        total_count=total,
        pass_score=score,
        agents=agent_verdicts.copy(),
        feedback=feedback,
    )


def _with_missing_reviews(verdict: FinalVerdict, best_case: FinalVerdict, *, approvals: int) -> FinalVerdict:
    """Settle a verdict when at least one review is missing.

    Args:
        verdict: The outcome with every missing review counted as no approval.
        best_case: The outcome had every missing review been an approval.
        approvals: How many real approvals there are.

    Returns:
        ``request_changes`` when the reviews that exist already decide against
        the change, ``approve`` when real approvals suffice, and
        ``inconclusive`` otherwise.
    """
    if best_case != "approve":
        return best_case
    # A threshold of 0 passes without a single approval; with reviews missing
    # that would be an approval nobody gave.
    return "approve" if verdict == "approve" and approvals > 0 else "inconclusive"


def _apply_strategy(
    strategy: AggregatorStrategy,
    verdicts: list[AgentVerdict],
    cfg: AggregatorConfig,
    pass_threshold: float,
) -> tuple[float, FinalVerdict]:
    """Apply *strategy* and return ``(pass_score, verdict)``.

    Pass score is always the fraction of *approve weight* over total weight.
    The verdict reflects the strategy-specific decision rule.
    """
    if not verdicts:
        # No agents → nothing to gate; default to approve so missing config
        # never blocks merges.  Pass score = 1.0 to reflect that.
        return 1.0, "approve"

    total = len(verdicts)
    approves = sum(1 for v in verdicts if v.verdict == "approve")

    if strategy == "any":
        score = approves / total
        verdict: FinalVerdict = "approve" if approves >= 1 else "request_changes"
        return score, verdict

    if strategy == "all":
        score = approves / total
        verdict = "approve" if approves == total else "request_changes"
        return score, verdict

    if strategy == "majority":
        score = approves / total
        # Strict majority - half is not enough, matches "more approve than
        # reject" semantics; ties fall to request_changes (safe default).
        verdict = "approve" if approves > total - approves else "request_changes"
        return score, verdict

    # weighted
    return _weighted(verdicts, cfg, pass_threshold)


def _weighted(
    verdicts: list[AgentVerdict],
    cfg: AggregatorConfig,
    pass_threshold: float,
) -> tuple[float, FinalVerdict]:
    """Weighted aggregation: sum approve weight, compare to threshold."""
    total_weight = 0.0
    approve_weight = 0.0
    for v in verdicts:
        weight = _weight_for(v, cfg.weights)
        total_weight += weight
        if v.verdict == "approve":
            approve_weight += weight
    if math.isclose(total_weight, 0.0, abs_tol=1e-12):
        # No weights match → fall back to fraction of approvals.
        approves = sum(1 for v in verdicts if v.verdict == "approve")
        score = approves / len(verdicts)
    else:
        score = approve_weight / total_weight
    verdict: FinalVerdict = "approve" if score >= pass_threshold else "request_changes"
    return score, verdict


def _weight_for(verdict: AgentVerdict, weights: dict[str, float]) -> float:
    """Look up a weight by role first, then by model. Default 1.0 when absent."""
    if verdict.role in weights:
        return weights[verdict.role]
    if verdict.model in weights:
        return weights[verdict.model]
    # When the user supplied weights at all but this voter is absent, treat
    # it as un-weighted (1.0) so missing entries do not silently zero out.
    return 1.0


def _summarise_stage(
    name: str,
    verdict: FinalVerdict,
    approves: int,
    total: int,
    score: float,
) -> str:
    """Compose a short human-readable line for a stage verdict."""
    state = "approved" if verdict == "approve" else verdict
    return f"stage {name!r} {state} ({approves}/{total} agents, score={score:.2f})"


def _fold_stages(pipeline: ReviewPipeline, outcomes: list[FinalVerdict]) -> FinalVerdict:
    """Apply the pipeline rule to stage outcomes; only ``approve`` passes."""
    # A stage configured with strategy=="all" is treated as a hard gate:
    # if it fails, the pipeline fails regardless of upstream tolerance.
    # This matches operator intent for the "final_gate" pattern (a single
    # authoritative reviewer that must approve).
    hard_gate_failure = any(
        outcome != "approve" and pipeline.stages[idx].aggregator.strategy == "all"
        for idx, outcome in enumerate(outcomes)
    )
    score = outcomes.count("approve") / len(outcomes)
    if hard_gate_failure or score < pipeline.pass_threshold:
        return "request_changes"
    return "approve"


def aggregate_pipeline(
    pipeline: ReviewPipeline,
    stage_verdicts: list[StageVerdict],
    *,
    unscoped_paths: tuple[str, ...] = (),
) -> PipelineVerdict:
    """Fold stage verdicts into a final pipeline verdict.

    A pipeline approves when the fraction of approving stages meets the
    pipeline-level ``pass_threshold``.  When ``pass_threshold`` is the
    default (0.5) and exactly one stage runs, this matches today's
    single-pass verifier semantics.  An inconclusive stage does not count as
    passed; it makes the pipeline inconclusive when its approval would have
    changed the outcome.

    Args:
        pipeline: The pipeline spec.
        stage_verdicts: Stage verdicts in execution order.
        unscoped_paths: Changed paths matched by no convention at resolution time.

    Returns:
        :class:`PipelineVerdict`.
    """
    if not stage_verdicts:
        return PipelineVerdict(
            verdict="approve",
            feedback="no stages ran",
            pass_score=1.0,
            stages=[],
            block_on_fail=pipeline.block_on_fail,
            unscoped_paths=unscoped_paths,
        )

    total = len(stage_verdicts)
    outcomes = [s.verdict for s in stage_verdicts]
    passed = outcomes.count("approve")
    score = passed / total
    verdict = _fold_stages(pipeline, outcomes)
    if "inconclusive" in outcomes:
        best_case = _fold_stages(pipeline, ["approve" if o == "inconclusive" else o for o in outcomes])
        verdict = _with_missing_reviews(verdict, best_case, approvals=passed)

    feedback = (
        f"pipeline {verdict} ({passed}/{total} stages passed, "
        f"score={score:.2f}, threshold={pipeline.pass_threshold:.2f})"
    )
    return PipelineVerdict(
        verdict=verdict,
        feedback=feedback,
        pass_score=score,
        stages=stage_verdicts.copy(),
        block_on_fail=pipeline.block_on_fail,
        unscoped_paths=unscoped_paths,
    )
