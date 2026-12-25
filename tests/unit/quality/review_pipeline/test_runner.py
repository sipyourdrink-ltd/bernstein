"""Runner tests for the review pipeline DSL.

Covers:
* Single-stage parallel execution.
* Multi-stage propagation through the bulletin board.
* Janitor block-on-fail integration.
* HMAC audit per-stage breakdown.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bernstein.core.communication.bulletin import BulletinBoard
from bernstein.core.quality.review_pipeline import (
    AgentSpec,
    AggregatorConfig,
    DiffSource,
    ReviewPipeline,
    StageSpec,
    run_pipeline_sync,
    should_block_merge,
    to_cross_model_verdict,
)


def _diff_src(text: str = "+ added line") -> DiffSource:
    return DiffSource(title="t", description="d", diff=text)


def _approve_response(*, role: str = "r") -> str:
    return json.dumps({"verdict": "approve", "feedback": f"{role} ok", "issues": []})


def _reject_response(*, role: str = "r") -> str:
    return json.dumps(
        {
            "verdict": "request_changes",
            "feedback": f"{role} concerns",
            "issues": [f"issue from {role}"],
        }
    )


def _make_stub(behaviour: dict[str, str]) -> Any:
    """Build a fake LLM caller; ``behaviour`` maps model→raw response."""
    seen: list[str] = []

    async def caller(*, prompt: str, model: str, **_: object) -> str:
        seen.append(model)
        if model in behaviour:
            return behaviour[model]
        return _approve_response()

    caller.seen = seen  # type: ignore[attr-defined]
    return caller


class TestSingleStageParallel:
    def test_parallel_agents_all_approve(self) -> None:
        stage = StageSpec(
            name="cheap",
            parallelism=3,
            agents=[
                AgentSpec(role="lint", model="m1"),
                AgentSpec(role="tests", model="m2"),
                AgentSpec(role="security", model="m3"),
            ],
            aggregator=AggregatorConfig(strategy="majority"),
        )
        pipeline = ReviewPipeline(stages=[stage])
        caller = _make_stub({"m1": _approve_response(), "m2": _approve_response(), "m3": _approve_response()})
        verdict = run_pipeline_sync(pipeline, _diff_src(), llm_caller=caller)
        assert verdict.verdict == "approve"
        assert len(verdict.stages) == 1
        assert verdict.stages[0].approve_count == 3

    def test_parallelism_capped_by_agents(self) -> None:
        stage = StageSpec(
            name="s",
            parallelism=8,  # more than agents
            agents=[AgentSpec(role="a", model="m1")],
            aggregator=AggregatorConfig(strategy="any"),
        )
        pipeline = ReviewPipeline(stages=[stage])
        caller = _make_stub({"m1": _approve_response()})
        verdict = run_pipeline_sync(pipeline, _diff_src(), llm_caller=caller)
        assert verdict.verdict == "approve"

    def test_llm_failure_is_inconclusive(self) -> None:
        async def caller(*, prompt: str, model: str, **_: object) -> str:
            raise RuntimeError("boom")

        stage = StageSpec(
            name="s",
            parallelism=1,
            agents=[AgentSpec(role="r", model="m")],
            aggregator=AggregatorConfig(strategy="any"),
        )
        pipeline = ReviewPipeline(stages=[stage])
        verdict = run_pipeline_sync(pipeline, _diff_src(), llm_caller=caller)
        assert verdict.verdict == "inconclusive"
        assert verdict.stages[0].agents[0].confidence == 0.0


class TestMultiStagePropagation:
    def test_second_stage_sees_first_stage_findings(self) -> None:
        captured_prompts: list[str] = []

        async def caller(*, prompt: str, model: str, **_: object) -> str:
            captured_prompts.append(prompt)
            if model == "stage1-model":
                return _reject_response(role="lint")
            return _approve_response(role="senior")

        s1 = StageSpec(
            name="cheap",
            parallelism=1,
            agents=[AgentSpec(role="lint", model="stage1-model")],
            aggregator=AggregatorConfig(strategy="any"),
        )
        s2 = StageSpec(
            name="senior",
            parallelism=1,
            agents=[AgentSpec(role="senior", model="stage2-model")],
            aggregator=AggregatorConfig(strategy="any"),
        )
        pipeline = ReviewPipeline(stages=[s1, s2], pass_threshold=0.5)
        board = BulletinBoard()
        verdict = run_pipeline_sync(pipeline, _diff_src(), llm_caller=caller, bulletin=board)

        # Stage 2's prompt must include stage 1's findings.
        s2_prompt = captured_prompts[1]
        assert "Prior stage findings" in s2_prompt
        assert "cheap" in s2_prompt
        assert "lint" in s2_prompt

        # Bulletin board got the stage findings posted.
        msgs = [m.content for m in board.read_since(0)]
        assert any("[cheap/lint]" in m for m in msgs)

        # Pipeline majority: 1 fail + 1 approve under threshold 0.5 → approve.
        assert verdict.pass_score == pytest.approx(0.5)


class TestSupersetRule:
    def test_one_stage_one_agent_matches_legacy(self) -> None:
        """Single-stage, single-agent pipeline reproduces single-pass verifier."""
        stage = StageSpec(
            name="legacy",
            parallelism=1,
            agents=[AgentSpec(role="reviewer", model="anthropic/claude-haiku-4-5-20251001")],
            aggregator=AggregatorConfig(strategy="any"),
        )
        pipeline = ReviewPipeline(stages=[stage])
        caller = _make_stub({"anthropic/claude-haiku-4-5-20251001": _approve_response()})
        verdict = run_pipeline_sync(pipeline, _diff_src(), llm_caller=caller)
        assert verdict.verdict == "approve"

        legacy = to_cross_model_verdict(verdict)
        assert legacy.verdict == "approve"
        assert legacy.reviewer_model == "anthropic/claude-haiku-4-5-20251001"


class TestJanitorBlockOnFail:
    def test_block_on_failing_pipeline(self) -> None:
        stage = StageSpec(
            name="s",
            parallelism=1,
            agents=[AgentSpec(role="r", model="m")],
            aggregator=AggregatorConfig(strategy="all"),
        )
        pipeline = ReviewPipeline(stages=[stage], block_on_fail=True)
        caller = _make_stub({"m": _reject_response()})
        verdict = run_pipeline_sync(pipeline, _diff_src(), llm_caller=caller)
        assert verdict.verdict == "request_changes"
        assert should_block_merge(verdict) is True

        legacy = to_cross_model_verdict(verdict)
        assert legacy.verdict == "request_changes"
        assert legacy.issues  # populated from issues

    def test_no_block_when_disabled(self) -> None:
        stage = StageSpec(
            name="s",
            parallelism=1,
            agents=[AgentSpec(role="r", model="m")],
            aggregator=AggregatorConfig(strategy="all"),
        )
        pipeline = ReviewPipeline(stages=[stage], block_on_fail=False)
        caller = _make_stub({"m": _reject_response()})
        verdict = run_pipeline_sync(pipeline, _diff_src(), llm_caller=caller)
        assert should_block_merge(verdict) is False


class TestHMACAuditBreakdown:
    def test_audit_log_records_each_stage(self, tmp_path: Path) -> None:
        from bernstein.core.security.audit import AuditLog

        # Provide an explicit key so we avoid disk-permission probes.
        key_path = tmp_path / "audit.key"
        key_path.write_text("00" * 32)
        key_path.chmod(0o600)
        log = AuditLog(audit_dir=tmp_path / "audit", key_path=key_path)

        s1 = StageSpec(
            name="cheap",
            parallelism=1,
            agents=[AgentSpec(role="lint", model="m1")],
            aggregator=AggregatorConfig(strategy="any"),
        )
        s2 = StageSpec(
            name="senior",
            parallelism=1,
            agents=[AgentSpec(role="senior", model="m2")],
            aggregator=AggregatorConfig(strategy="any"),
        )
        pipeline = ReviewPipeline(stages=[s1, s2])
        caller = _make_stub({"m1": _approve_response(), "m2": _approve_response()})
        run_pipeline_sync(
            pipeline,
            DiffSource(title="t", description="d", diff="+x", pr_number=42),
            llm_caller=caller,
            audit_log=log,
        )

        events: list[dict[str, Any]] = []
        for f in sorted((tmp_path / "audit").glob("*.jsonl")):
            for line in f.read_text().splitlines():
                line = line.strip()
                if line:
                    events.append(json.loads(line))
        types = [e["event_type"] for e in events]
        assert "review_pipeline.start" in types
        assert types.count("review_pipeline.stage") == 2
        assert "review_pipeline.complete" in types

        # Stage rows carry stage-level breakdown.
        stage_rows = [e for e in events if e["event_type"] == "review_pipeline.stage"]
        names = sorted(r["details"]["stage"] for r in stage_rows)
        assert names == ["cheap", "senior"]
        assert all("agents" in r["details"] and isinstance(r["details"]["agents"], list) for r in stage_rows)


def _raising(exc: Exception) -> Any:
    async def caller(*, prompt: str, model: str, **_: object) -> str:
        raise exc

    return caller


def _one_agent_pipeline(strategy: str = "any", *, block_on_fail: bool = True) -> ReviewPipeline:
    stage = StageSpec(
        name="s",
        agents=[AgentSpec(role="r", model="m")],
        aggregator=AggregatorConfig(strategy=strategy),  # type: ignore[arg-type]
    )
    return ReviewPipeline(stages=[stage], block_on_fail=block_on_fail)


class TestReviewThatDidNotHappen:
    """A failed call or an unreadable reply is never counted as an approval."""

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("provider down"),
            TimeoutError("too slow"),
            OSError("connection reset"),
            ValueError("OPENROUTER_API_KEY is not set"),
        ],
        ids=["runtime", "timeout", "os", "missing-key"],
    )
    @pytest.mark.parametrize("strategy", ["any", "all", "majority", "weighted"])
    def test_failed_call_is_inconclusive(self, exc: Exception, strategy: str) -> None:
        verdict = run_pipeline_sync(_one_agent_pipeline(strategy), _diff_src(), llm_caller=_raising(exc))

        agent = verdict.stages[0].agents[0]
        assert agent.verdict == "inconclusive"
        assert agent.inconclusive_reason == "runner-died-before-output"
        assert verdict.stages[0].approve_count == 0
        assert verdict.verdict == "inconclusive"

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "not json",
            '[{"verdict": "approve"}]',
            '"approve"',
            '{"feedback": "no verdict"}',
            '{"verdict": "maybe"}',
            '{"verdict": null}',
        ],
        ids=["empty", "prose", "list", "string", "missing", "unknown", "null"],
    )
    def test_unreadable_reply_is_inconclusive(self, raw: str) -> None:
        verdict = run_pipeline_sync(_one_agent_pipeline(), _diff_src(), llm_caller=_make_stub({"m": raw}))

        agent = verdict.stages[0].agents[0]
        assert agent.verdict == "inconclusive"
        assert agent.inconclusive_reason == "evidence-unreadable"
        assert verdict.verdict == "inconclusive"

    def test_inconclusive_holds_the_merge_only_when_the_pipeline_blocks(self) -> None:
        down = _raising(RuntimeError("down"))
        assert should_block_merge(run_pipeline_sync(_one_agent_pipeline(), _diff_src(), llm_caller=down)) is True
        advisory = run_pipeline_sync(_one_agent_pipeline(block_on_fail=False), _diff_src(), llm_caller=down)
        assert should_block_merge(advisory) is False

    def test_adapted_verdict_stays_inconclusive(self) -> None:
        verdict = run_pipeline_sync(_one_agent_pipeline(), _diff_src(), llm_caller=_raising(RuntimeError("down")))
        adapted = to_cross_model_verdict(verdict)
        assert adapted.verdict == "inconclusive"
        assert adapted.inconclusive_reason == "runner-died-before-output"
        assert adapted.issues == []

    def test_next_stage_is_told_that_the_review_did_not_happen(self) -> None:
        prompts: dict[str, str] = {}

        async def caller(*, prompt: str, model: str, **_: object) -> str:
            prompts[model] = prompt
            if model == "m1":
                raise RuntimeError("down")
            return _approve_response()

        pipeline = ReviewPipeline(
            stages=[
                StageSpec(name="first", agents=[AgentSpec(role="lint", model="m1")]),
                StageSpec(name="second", agents=[AgentSpec(role="senior", model="m2")]),
            ]
        )
        run_pipeline_sync(pipeline, _diff_src(), llm_caller=caller)

        assert "### first - inconclusive" in prompts["m2"]
        assert "### first - approved" not in prompts["m2"]

    def test_audit_names_the_reviewer_that_failed_in_an_approving_stage(self, tmp_path: Path) -> None:
        from bernstein.core.security.audit import AuditLog

        key_path = tmp_path / "audit.key"
        key_path.write_text("00" * 32)
        key_path.chmod(0o600)
        log = AuditLog(audit_dir=tmp_path / "audit", key_path=key_path)

        async def caller(*, prompt: str, model: str, **_: object) -> str:
            if model == "m3":
                raise RuntimeError("secret-looking provider text")
            return _approve_response()

        stage = StageSpec(
            name="cheap",
            parallelism=5,
            agents=[AgentSpec(role=f"role{i}", model=f"m{i}") for i in range(1, 6)],
            aggregator=AggregatorConfig(strategy="majority"),
        )
        verdict = run_pipeline_sync(ReviewPipeline(stages=[stage]), _diff_src(), llm_caller=caller, audit_log=log)

        assert verdict.verdict == "approve"
        assert (verdict.stages[0].approve_count, verdict.stages[0].total_count) == (4, 5)

        text = "".join(f.read_text() for f in sorted((tmp_path / "audit").glob("*.jsonl")))
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        row = next(e for e in events if e["event_type"] == "review_pipeline.stage")
        failed = [a for a in row["details"]["agents"] if a["verdict"] == "inconclusive"]
        assert [(a["role"], a["model"], a["inconclusive_reason"]) for a in failed] == [
            ("role3", "m3", "runner-died-before-output")
        ]
        assert "secret-looking provider text" not in text
        complete = next(e for e in events if e["event_type"] == "review_pipeline.complete")
        assert complete["details"]["verdict"] == "approve"
        assert complete["details"]["missing_reviews"] == ["cheap/role3 (m3): runner-died-before-output"]
