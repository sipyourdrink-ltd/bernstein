"""Cross-model verification: route completed task diffs to a different model for review.

Writer != reviewer. After an agent finishes, the git diff is sent to a different
model with a focused code-review prompt. Uses a cheap model; configurable per-task
and globally via OrchestratorConfig.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from bernstein.core.defaults import REVIEWER_MODEL_CLAUDE, REVIEWER_MODEL_GEMINI
from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.git.git_basic import FULL_TEXT, binary_files_last
from bernstein.core.knowledge.conventions import (
    file_review_finding,
    get_active_conventions,
)
from bernstein.core.llm import call_llm
from bernstein.core.persistence.fingerprint import default_store, memoize_persistent

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.models import Task
    from bernstein.core.voting import VotingConfig

logger = logging.getLogger(__name__)

# Per-workdir memoized call cache.  Tests pass a fresh ``tmp_path`` for
# each run, so each test gets an isolated store; in production every
# orchestrator process binds to a single project root.
_memoized_calls: dict[Path, Any] = {}


class UnreadableReviewError(RuntimeError):
    """The reviewer answered, but the reply holds no verdict."""

    def __init__(self, verdict: CrossModelVerdict) -> None:
        super().__init__(verdict.feedback)
        self.verdict = verdict


async def _raw_review_call(
    *,
    reviewer_model: str,
    provider: str,
    prompt: str,
    max_tokens: int,
) -> str:
    """Underlying reviewer LLM call.

    Wrapped by ``memoize_persistent`` on first use; a change to *this*
    function's body invalidates every cached entry - that is the whole
    point of fingerprint memoization.

    Raises:
        UnreadableReviewError: The reply holds no verdict. Raising keeps it
            out of the cache, so the next attempt asks the reviewer again.
    """
    raw = await call_llm(
        prompt=prompt,
        model=reviewer_model,
        provider=provider,
        max_tokens=max_tokens,
        temperature=0.0,
    )
    parsed = _parse_response(raw, reviewer_model)
    if parsed.verdict == "inconclusive":
        raise UnreadableReviewError(parsed)
    return raw


def _memoized_review_call(workdir: Path) -> Any:
    """Return the memoized review-call coroutine for *workdir*."""
    cached = _memoized_calls.get(workdir)
    if cached is None:
        store = default_store(workdir)
        cached = memoize_persistent(store, site="cross_model_verifier")(_raw_review_call)
        _memoized_calls[workdir] = cached
    return cached


#: Whether a review that did not take place (the reviewer could not be reached,
#: or its reply could not be read) holds a merge wherever a requested change
#: would. This is the single place that decides it: the review pipeline, the
#: ``intent_verification`` gate and the cross-model check all read it. Either
#: way the outcome is recorded as ``inconclusive``, never as an approval.
REVIEW_OUTAGE_HOLDS_MERGE: bool = True

# Reason codes for an ``inconclusive`` review, from ``INCONCLUSIVE_REASONS`` in
# ``gate_pipeline``.
REVIEW_CALL_FAILED = "runner-died-before-output"
REVIEW_REPLY_UNREADABLE = "evidence-unreadable"

# Cost-control constants
_MAX_DIFF_CHARS = 12_000
_MAX_TOKENS = 512
_PROVIDER = "openrouter"
_REVIEWER_GEMINI_FLASH = REVIEWER_MODEL_GEMINI
_REVIEWER_CLAUDE_HAIKU = REVIEWER_MODEL_CLAUDE
_DEFAULT_REVIEWER = _REVIEWER_GEMINI_FLASH

# Model family -> cheap reviewer from a different provider
_WRITER_TO_REVIEWER: dict[str, str] = {
    "claude": _REVIEWER_GEMINI_FLASH,
    "gemini": _REVIEWER_CLAUDE_HAIKU,
    "gpt": _REVIEWER_GEMINI_FLASH,
    "codex": _REVIEWER_CLAUDE_HAIKU,
    "qwen": _REVIEWER_CLAUDE_HAIKU,
}

_REVIEW_PROMPT_TEMPLATE = """\
You are a code reviewer. A different AI agent wrote the code below. Review it \
for correctness, security, style, and scope.

## Task
**Title:** {title}
**Description:**
{description}

## Diff
```diff
{diff}
```

## Instructions
Focus on:
1. Correctness - does the diff accomplish what the task description asks?
2. Security - any obvious vulnerabilities (injection, hardcoded secrets, \
insecure defaults, missing auth checks)?
3. Bugs - off-by-one errors, missing error handling for likely failures.
4. Style - obvious violations only: unused imports, dead code, inconsistent \
naming, gratuitous complexity. Skip minor formatting. \
Project conventions: Python 3.12+, strict typing (no Any, no untyped dicts), \
dataclasses/TypedDict instead of raw dicts, ruff for lint/format.
5. Scope - did the diff change files or behaviour clearly outside the task's \
stated scope? Flag only clear overreach, not incidental changes.

{conventions_block}Output a JSON object with exactly these fields:
{{
  "verdict": "approve | request_changes",
  "feedback": "One or two sentence summary",
  "issues": ["Specific issue 1", "Specific issue 2"]
}}

Output ONLY the JSON. No markdown fences. No extra text.
"""


@dataclass(frozen=True)
class CrossModelVerifierConfig:
    """Configuration for cross-model code review.

    Attributes:
        enabled: Master on/off switch.
        reviewer_model: OpenRouter model for review (None = auto-select based on writer).
        provider: LLM provider key passed to call_llm.
        max_diff_chars: Truncate diff at this length for cost control.
        max_tokens: Token cap for the reviewer response.
        block_on_issues: When True, a ``request_changes`` verdict prevents merge
            and creates a fix task, and a review that did not take place
            prevents merge without a fix task (see
            ``REVIEW_OUTAGE_HOLDS_MERGE``).  When False, both are logged only.
        voting_config: When set, enables multi-model voting via VotingProtocol.
            voter_models must also be supplied to verify_with_cross_model.
            When None, single-reviewer QUORUM(1,1) behaviour is used.
    """

    enabled: bool = True
    reviewer_model: str | None = None
    provider: str = _PROVIDER
    max_diff_chars: int = _MAX_DIFF_CHARS
    max_tokens: int = _MAX_TOKENS
    block_on_issues: bool = True
    voting_config: VotingConfig | None = None


@dataclass(frozen=True)
class CrossModelVerdict:
    """Result of a cross-model code review.

    Attributes:
        verdict: "approve", "request_changes", or "inconclusive" when no
            review took place.
        feedback: One-line summary from the reviewer.
        issues: Specific issues found (empty when approved or inconclusive).
        reviewer_model: Model that performed the review.
        writer_model: Model that wrote the code being reviewed.
        inconclusive_reason: Why there is no review, as a reason code from
            ``INCONCLUSIVE_REASONS``; empty for the other verdicts.
    """

    verdict: Literal["approve", "request_changes", "inconclusive"]
    feedback: str
    issues: list[str] = field(default_factory=list[str])
    reviewer_model: str = ""
    writer_model: str = ""
    inconclusive_reason: str = ""


def select_reviewer_model(writer_model: str, override: str | None = None) -> str:
    """Choose a reviewer that differs from the writer.

    Args:
        writer_model: Model identifier used by the writing agent.
        override: Explicit model override (per-task or global config).

    Returns:
        OpenRouter model identifier for the reviewer.
    """
    if override:
        if override.strip().lower() == writer_model.strip().lower():
            raise ValueError(
                f"non-independent reviewer: override model '{override}' "
                f"collides with writer model '{writer_model}' on model axis"
            )
        return override
    lower = writer_model.lower()
    for prefix, reviewer in _WRITER_TO_REVIEWER.items():
        if prefix in lower:
            return reviewer
    return _DEFAULT_REVIEWER


def _get_diff(worktree_path: Path, owned_files: list[str]) -> str:
    """Get the git diff from a worktree, truncation handled by caller."""
    try:
        cmd = ["git", "diff", *FULL_TEXT, "HEAD~1", "--"]
        if owned_files:
            cmd.extend(owned_files)
        git_args, git_env = agent_git(cmd[1:], worktree_path)
        result = subprocess.run(
            ["git", *git_args],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            **git_env,
        )
        diff = result.stdout.strip()
        if not diff:
            # Fallback: uncommitted staged changes
            git_args, git_env = agent_git(["diff", *FULL_TEXT, "HEAD", "--"], worktree_path)
            result = subprocess.run(
                ["git", *git_args],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                **git_env,
            )
            diff = result.stdout.strip()
        return binary_files_last(diff) or "(no diff available)"
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("cross_model_verifier: git diff failed: %s", exc)
        return "(failed to get git diff)"


def _build_prompt(task: Task, diff: str, conventions_block: str = "") -> str:
    # ``conventions_block`` is pre-rendered by the caller and already ends
    # in a blank line when non-empty, so an empty one leaves the prompt
    # byte-identical to what it was before conventions existed.
    return _REVIEW_PROMPT_TEMPLATE.format(
        title=task.title,
        description=task.description[:2000],
        diff=diff,
        conventions_block=conventions_block,
    )


def _parse_response(raw: str, reviewer_model: str, writer_model: str = "") -> CrossModelVerdict:
    """Parse the reviewer LLM response into a CrossModelVerdict.

    A reply that is not a JSON object, or that carries no known verdict, is
    not a review: the result is "inconclusive", never "approve".
    """
    text = raw.strip()
    # Strip markdown code fences
    if text.startswith("```"):
        text = "\n".join(line for line in text.splitlines() if not line.strip().startswith("```")).strip()

    parsed: object = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}") + 1
        if start >= 0 and end > start:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(text[start:end])

    data = cast("dict[str, object]", parsed) if isinstance(parsed, dict) else {}
    raw_verdict = str(data.get("verdict", "")).strip().lower()
    verdict: Literal["approve", "request_changes"]
    if raw_verdict == "request_changes":
        verdict = "request_changes"
    elif raw_verdict == "approve":
        verdict = "approve"
    else:
        problem = "unknown or missing verdict" if data else "unparseable response, possibly cut off"
        logger.warning("cross_model_verifier: %s - no review took place: %.200s", problem, text)
        return CrossModelVerdict(
            verdict="inconclusive",
            feedback=f"Reviewer reply could not be used ({problem}) - no review took place",
            issues=[],
            reviewer_model=reviewer_model,
            writer_model=writer_model,
            inconclusive_reason=REVIEW_REPLY_UNREADABLE,
        )

    issues_raw: object = data.get("issues", [])
    issues: list[str] = []
    if isinstance(issues_raw, list):
        issues = [str(item) for item in cast("list[object]", issues_raw)]

    return CrossModelVerdict(
        verdict=verdict,
        feedback=str(data.get("feedback", "")),
        issues=issues,
        reviewer_model=reviewer_model,
        writer_model=writer_model,
    )


async def verify_with_cross_model(
    task: Task,
    worktree_path: Path,
    writer_model: str,
    config: CrossModelVerifierConfig,
    *,
    voter_models: list[str] | None = None,
) -> CrossModelVerdict:
    """Run a cross-model review on a completed task's diff.

    When ``config.voting_config`` is set and ``voter_models`` is provided,
    delegates to :class:`~bernstein.core.voting.VotingProtocol` for multi-model
    consensus.  Otherwise falls back to single-reviewer QUORUM(1, 1) behaviour
    for full backward compatibility.

    When the reviewer cannot be reached or its reply holds no verdict, returns
    "inconclusive": no review took place.  Nothing is cached or recorded in the
    rework ledger then, so a later attempt asks the reviewer again.

    Args:
        task: The completed task.
        worktree_path: Path to the agent's git worktree (or main workdir).
        writer_model: Model that wrote the code - used to select a different reviewer.
        config: Verifier configuration.
        voter_models: Explicit list of voter model identifiers for multi-model
            voting.  Required when ``config.voting_config`` is set.

    Returns:
        CrossModelVerdict with an approve, request_changes or inconclusive
        verdict.
    """
    # --- Multi-model voting path ---
    if config.voting_config is not None and voter_models:
        from bernstein.core.voting import VotingProtocol

        protocol = VotingProtocol(config.voting_config)
        result = await protocol.collect_votes(
            task=task,
            worktree_path=worktree_path,
            voter_models=voter_models,
            verifier_cfg=config,
        )
        issues: list[str] = []
        if result.final_verdict == "request_changes":
            issues = [f"{v.voter_model}: {v.reasoning}" for v in result.votes if v.verdict == "request_changes"]
        return CrossModelVerdict(
            verdict=result.final_verdict,
            feedback=result.reasoning,
            issues=issues,
            reviewer_model=", ".join(voter_models),
            writer_model=writer_model,
        )

    # --- Single-reviewer path (backward-compatible QUORUM 1-of-1) ---
    reviewer = select_reviewer_model(writer_model, override=config.reviewer_model)

    diff = _get_diff(worktree_path, task.owned_files)
    if len(diff) > config.max_diff_chars:
        diff = diff[: config.max_diff_chars] + "\n... (truncated)"

    # Build conventions block for prompt injection
    try:
        # A worktree lives at .sdd/worktrees/<slug>, so the receipts sit one
        # level up. A checkout that is not a worktree keeps its own .sdd.
        parent_sdd = worktree_path.parent / ".sdd"
        sdd_dir = parent_sdd if parent_sdd.exists() else worktree_path / ".sdd"
        active_receipts, _ = get_active_conventions(sdd_dir, workdir=worktree_path)
        if active_receipts:
            conventions_block = (
                "## Active conventions\n"
                + "\n".join(f"- {r.rule_text} (file: {r.subject_path}, version: {r.version})" for r in active_receipts)
                + "\n\n"
            )
        else:
            conventions_block = ""
    except Exception as exc:
        logger.debug("cross_model_verifier: failed to load active conventions: %s", exc)
        conventions_block = ""

    prompt = _build_prompt(task, diff, conventions_block)
    logger.info(
        "cross_model_verifier: task=%s writer=%s reviewer=%s diff_chars=%d",
        task.id,
        writer_model,
        reviewer,
        len(diff),
    )

    from bernstein.core.routing.outbound_coverage import (
        get_active_outbound_recorder,
        in_recorded_call_scope,
    )

    _recorder = get_active_outbound_recorder()
    if _recorder is not None:
        try:
            _recorder.check_and_record(
                prompt=prompt,
                model=reviewer,
                provider=config.provider,
                max_tokens=config.max_tokens,
                temperature=0.0,
            )
        except Exception as _rec_exc:
            logger.debug("Outbound recorder error: %s", _rec_exc)

    try:
        with in_recorded_call_scope():
            raw = await _memoized_review_call(worktree_path)(
                reviewer_model=reviewer,
                provider=config.provider,
                prompt=prompt,
                max_tokens=config.max_tokens,
            )
    except UnreadableReviewError as exc:
        return replace(exc.verdict, writer_model=writer_model)
    except (TimeoutError, RuntimeError, OSError, ValueError) as exc:
        # ValueError is how the client reports a missing API key; a rejected
        # key arrives as RuntimeError. Both mean the same here.
        logger.warning(
            "cross_model_verifier: LLM call failed for task %s: %s - no review took place",
            task.id,
            exc,
        )
        return CrossModelVerdict(
            verdict="inconclusive",
            feedback=f"Reviewer call failed: {exc}",
            issues=[],
            reviewer_model=reviewer,
            writer_model=writer_model,
            inconclusive_reason=REVIEW_CALL_FAILED,
        )

    verdict = _parse_response(raw, reviewer, writer_model=writer_model)
    logger.info(
        "cross_model_verifier: task=%s verdict=%s issues=%d",
        task.id,
        verdict.verdict,
        len(verdict.issues),
    )

    # File convention receipts for request_changes verdicts (never break the pipeline on filing failure)
    if verdict.verdict == "request_changes" and verdict.issues:
        for issue in verdict.issues:
            try:
                file_review_finding(
                    sdd_dir=sdd_dir,
                    workdir=worktree_path,
                    task_id=task.id,
                    issue_text=issue,
                    owned_files=task.owned_files,
                    decided_by=verdict.reviewer_model,
                )
            except Exception as exc:
                logger.warning("cross_model_verifier: convention filing failed for issue %r: %s", issue, exc)

    _record_rework_sample(task=task, worktree_path=worktree_path, writer_model=writer_model, verdict=verdict)
    return verdict


def _record_rework_sample(
    *,
    task: Task,
    worktree_path: Path,
    writer_model: str,
    verdict: CrossModelVerdict,
) -> None:
    """Append a rework-ledger sample for the writer (model, effort, role).

    Verifier rejection is the canonical "rework" signal: it means the
    cheap implement model produced a diff that another model wouldn't
    sign off on. We tag the sample with ``triggered_by="verifier"`` so
    downstream consumers can slice the rate by trigger source.
    """
    try:
        from bernstein.core.routing.rework_ledger import default_ledger
    except ImportError:
        return
    outcome: Literal["rework", "success"] = "rework" if verdict.verdict == "request_changes" else "success"
    effort = (task.effort or "normal").lower()
    try:
        ledger = default_ledger(worktree_path)
        ledger.record(
            model=writer_model,
            effort=effort,
            phase=task.role,
            outcome=outcome,
            triggered_by="verifier",
        )
    except (OSError, ValueError) as exc:
        logger.debug("cross_model_verifier: ledger record failed: %s", exc)


def run_cross_model_verification_sync(
    task: Task,
    worktree_path: Path,
    writer_model: str,
    config: CrossModelVerifierConfig,
    *,
    voter_models: list[str] | None = None,
) -> CrossModelVerdict:
    """Synchronous wrapper for verify_with_cross_model.

    Runs the async verifier in a new event loop.  Safe to call from sync
    orchestrator code (no running loop in the orchestrator's main thread).

    Args:
        task: Completed task.
        worktree_path: Worktree path for git diff.
        writer_model: Model that wrote the code.
        config: Verifier configuration.
        voter_models: Voter model list forwarded to verify_with_cross_model.

    Returns:
        CrossModelVerdict.
    """
    return asyncio.run(verify_with_cross_model(task, worktree_path, writer_model, config, voter_models=voter_models))
