"""The default models for OpenRouter calls: one source, OpenRouter's spelling.

These checks are offline. They cannot tell whether a model is still served,
but they keep the templates on the shared defaults and refuse the Anthropic
API's own spelling (``claude-haiku-4-5-20251001``), which OpenRouter does not
list.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from bernstein.core.defaults import JUDGE_MODEL_CLAUDE, REVIEWER_MODEL_CLAUDE, REVIEWER_MODEL_GEMINI
from bernstein.core.quality.cross_model_verifier import select_reviewer_model
from bernstein.core.quality.integration_test_gen import IntegTestGenConfig
from bernstein.core.quality.janitor import JUDGE_MODEL, JUDGE_PROVIDER
from bernstein.core.quality.quality_gates import IntentVerificationConfig
from bernstein.core.quality.review_rubric import ReviewRubricConfig

_TEMPLATES = Path(__file__).resolve().parents[3] / "templates" / "review"
_SENIOR_REVIEWER = "anthropic/claude-opus-4.5"
_CLAUDE_ID = re.compile(r"anthropic/claude-[a-z]+-\d+(\.\d+)?")


def _template_models() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in sorted(_TEMPLATES.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for stage in data.get("stages", [data]):
            found.extend((path.name, agent["model"]) for agent in stage["agents"])
    return found


@pytest.mark.parametrize("model", [REVIEWER_MODEL_CLAUDE, JUDGE_MODEL_CLAUDE, _SENIOR_REVIEWER])
def test_claude_defaults_use_the_openrouter_spelling(model: str) -> None:
    assert _CLAUDE_ID.fullmatch(model)


def test_review_templates_use_the_shared_defaults() -> None:
    models = _template_models()

    assert models
    allowed = {REVIEWER_MODEL_GEMINI, REVIEWER_MODEL_CLAUDE, JUDGE_MODEL_CLAUDE, _SENIOR_REVIEWER}
    assert [entry for entry in models if entry[1] not in allowed] == []


def test_gate_defaults_use_the_shared_models() -> None:
    assert IntentVerificationConfig().model == REVIEWER_MODEL_GEMINI
    assert ReviewRubricConfig().model == REVIEWER_MODEL_GEMINI
    assert IntegTestGenConfig().model == REVIEWER_MODEL_GEMINI
    assert (JUDGE_MODEL, JUDGE_PROVIDER) == (JUDGE_MODEL_CLAUDE, "openrouter")


@pytest.mark.parametrize(
    ("writer", "reviewer"),
    [
        ("anthropic/claude-sonnet-4.5", REVIEWER_MODEL_GEMINI),
        ("google/gemini-3.5-flash-lite", REVIEWER_MODEL_CLAUDE),
        ("openai/gpt-5.4", REVIEWER_MODEL_GEMINI),
        ("openai/codex-mini", REVIEWER_MODEL_CLAUDE),
        ("qwen/qwen3-coder", REVIEWER_MODEL_CLAUDE),
    ],
)
def test_the_reviewer_comes_from_another_provider(writer: str, reviewer: str) -> None:
    assert select_reviewer_model(writer) == reviewer
    assert writer.split("/")[0] != reviewer.split("/")[0]
