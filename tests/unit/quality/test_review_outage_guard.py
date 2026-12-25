"""No reviewer failure may end up as a pass, on any path that asks a model."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bernstein.core.models import Task

from bernstein.core.quality.cross_model_verifier import (
    REVIEW_CALL_FAILED,
    REVIEW_REPLY_UNREADABLE,
    CrossModelVerifierConfig,
    run_cross_model_verification_sync,
)
from bernstein.core.quality.gate_pipeline import INCONCLUSIVE_REASONS
from bernstein.core.quality.quality_gates import IntentVerificationConfig, _verify_intent_async
from bernstein.core.quality.review_pipeline.runner import DiffSource, run_pipeline_sync
from bernstein.core.quality.review_pipeline.schema import AgentSpec, ReviewPipeline, StageSpec

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_FAILURES: dict[str, dict[str, object]] = {
    "rejected-key": {"side_effect": RuntimeError("401")},
    "missing-key": {"side_effect": ValueError("no API key")},
    "timeout": {"side_effect": TimeoutError()},
    "connection": {"side_effect": OSError("reset")},
    "empty": {"return_value": ""},
    "prose": {"return_value": "Looks good to me, approve. yes."},
    "list": {"return_value": '["approve", "yes"]'},
    "missing-verdict": {"return_value": '{"feedback": "approve", "reason": "yes"}'},
    "unknown-verdict": {"return_value": '{"verdict": "lgtm"}'},
}


def _task() -> Task:
    return Task(id="T-1", title="t", description="d", role="backend")


def _cross_model(tmp_path: Path, llm: AsyncMock) -> tuple[str, str]:
    with patch("bernstein.core.quality.cross_model_verifier.call_llm", new=llm):
        verdict = run_cross_model_verification_sync(_task(), tmp_path, "claude-sonnet", CrossModelVerifierConfig())
    return verdict.verdict, verdict.inconclusive_reason


def _pipeline(tmp_path: Path, llm: AsyncMock) -> tuple[str, str]:
    pipeline = ReviewPipeline(stages=[StageSpec(name="s", agents=[AgentSpec(role="r", model="m")])])
    verdict = run_pipeline_sync(pipeline, DiffSource(title="t", description="d", diff="+x"), llm_caller=llm)
    return verdict.verdict, verdict.stages[0].agents[0].inconclusive_reason


def _intent(tmp_path: Path, llm: AsyncMock) -> tuple[str, str]:
    with patch("bernstein.core.llm.call_llm", new=llm):
        verdict = asyncio.run(_verify_intent_async(_task(), tmp_path, IntentVerificationConfig(enabled=True)))
    return verdict.verdict, verdict.inconclusive_reason


@pytest.mark.parametrize("failure", list(_FAILURES))
@pytest.mark.parametrize("ask", [_cross_model, _pipeline, _intent])
def test_no_reviewer_failure_is_a_pass(
    tmp_path: Path, ask: Callable[[Path, AsyncMock], tuple[str, str]], failure: str
) -> None:
    llm = _FAILURES[failure]
    with patch("subprocess.run", return_value=MagicMock(stdout="+x\n")):
        verdict, reason = ask(tmp_path, AsyncMock(**llm))

    assert verdict == "inconclusive"
    assert reason == (REVIEW_CALL_FAILED if "side_effect" in llm else REVIEW_REPLY_UNREADABLE)


def test_reason_codes_belong_to_the_gate_vocabulary() -> None:
    """A gate that reports one of these codes must be a valid gate result."""
    assert {REVIEW_CALL_FAILED, REVIEW_REPLY_UNREADABLE} <= INCONCLUSIVE_REASONS
