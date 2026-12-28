"""Tests for cross-model verification pipeline."""

from __future__ import annotations

import asyncio
import json
import subprocess
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bernstein.core.cross_model_verifier import (
    CrossModelVerdict,
    CrossModelVerifierConfig,
    _build_prompt,
    _get_diff,
    _parse_response,
    run_cross_model_verification_sync,
    select_reviewer_model,
    verify_with_cross_model,
)
from bernstein.core.models import Task

from bernstein.core.defaults import REVIEWER_MODEL_GEMINI

if TYPE_CHECKING:
    from pathlib import Path


def _make_task(
    *,
    id: str = "T-001",
    title: str = "Add login endpoint",
    description: str = "Implement POST /auth/login",
    owned_files: list[str] | None = None,
) -> Task:
    return Task(
        id=id,
        title=title,
        description=description,
        role="backend",
        owned_files=owned_files or [],
    )


# ---------------------------------------------------------------------------
# select_reviewer_model
# ---------------------------------------------------------------------------


class TestSelectReviewerModel:
    def test_claude_writer_gets_gemini_reviewer(self) -> None:
        reviewer = select_reviewer_model("anthropic/claude-sonnet-4-20250514")
        assert "gemini" in reviewer

    def test_gemini_writer_gets_claude_reviewer(self) -> None:
        reviewer = select_reviewer_model("google/gemini-flash-1.5")
        assert "claude" in reviewer

    def test_codex_writer_gets_claude_reviewer(self) -> None:
        reviewer = select_reviewer_model("openai/codex-mini")
        assert "claude" in reviewer

    def test_override_takes_priority(self) -> None:
        override = "openai/gpt-5.4-mini"
        reviewer = select_reviewer_model("claude-sonnet", override=override)
        assert reviewer == override

    def test_reviewer_override_equal_to_writer_is_refused(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            select_reviewer_model("anthropic/claude-3-5-sonnet", override="anthropic/claude-3-5-sonnet")
        assert "non-independent" in str(excinfo.value).lower()

    def test_policy_refusal_names_the_colliding_axis(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            select_reviewer_model("openai/gpt-4o", override="openai/gpt-4o")
        msg = str(excinfo.value)
        assert "model" in msg or "adapter" in msg or "served" in msg or "family" in msg

    def test_unknown_writer_returns_default(self) -> None:
        reviewer = select_reviewer_model("some/unknown-model-xyz")
        assert reviewer  # returns non-empty default


# ---------------------------------------------------------------------------
# _get_diff
# ---------------------------------------------------------------------------


class TestGetDiff:
    def test_returns_diff_output(self, tmp_path: Path) -> None:
        mock_result = MagicMock()
        mock_result.stdout = "diff --git a/foo.py b/foo.py\n+print('hello')\n"
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            diff = _get_diff(tmp_path, [])
        assert "foo.py" in diff
        mock_run.assert_called_once()

    def test_falls_back_when_head1_empty(self, tmp_path: Path) -> None:
        empty_result = MagicMock()
        empty_result.stdout = ""
        fallback_result = MagicMock()
        fallback_result.stdout = "+fallback diff\n"
        with patch("subprocess.run", side_effect=[empty_result, fallback_result]):
            diff = _get_diff(tmp_path, [])
        assert "fallback" in diff

    def test_returns_placeholder_on_oserror(self, tmp_path: Path) -> None:
        with patch("subprocess.run", side_effect=OSError("no git")):
            diff = _get_diff(tmp_path, [])
        assert diff == "(failed to get git diff)"

    def test_returns_placeholder_on_timeout(self, tmp_path: Path) -> None:
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("git", 30)):
            diff = _get_diff(tmp_path, [])
        assert diff == "(failed to get git diff)"

    def test_passes_owned_files_to_git(self, tmp_path: Path) -> None:
        mock_result = MagicMock()
        mock_result.stdout = "+line\n"
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            _get_diff(tmp_path, ["src/foo.py", "src/bar.py"])
        cmd = mock_run.call_args[0][0]
        assert "src/foo.py" in cmd
        assert "src/bar.py" in cmd


# ---------------------------------------------------------------------------
# _parse_response
# ---------------------------------------------------------------------------


class TestParseResponse:
    def test_approve_verdict(self) -> None:
        raw = json.dumps({"verdict": "approve", "feedback": "Looks good.", "issues": []})
        verdict = _parse_response(raw, "google/gemini-flash-1.5")
        assert verdict.verdict == "approve"
        assert verdict.feedback == "Looks good."
        assert verdict.issues == []

    def test_request_changes_verdict(self) -> None:
        raw = json.dumps(
            {
                "verdict": "request_changes",
                "feedback": "SQL injection risk.",
                "issues": ["Unsanitised input in query"],
            }
        )
        verdict = _parse_response(raw, "google/gemini-flash-1.5")
        assert verdict.verdict == "request_changes"
        assert "SQL injection" in verdict.feedback
        assert len(verdict.issues) == 1

    def test_strips_markdown_fences(self) -> None:
        raw = "```json\n" + json.dumps({"verdict": "approve", "feedback": "OK", "issues": []}) + "\n```"
        verdict = _parse_response(raw, "g/m")
        assert verdict.verdict == "approve"

    def test_extracts_json_from_surrounding_text(self) -> None:
        inner = json.dumps({"verdict": "approve", "feedback": "Fine", "issues": []})
        raw = f"Here is my review:\n{inner}\nEnd."
        verdict = _parse_response(raw, "g/m")
        assert verdict.verdict == "approve"

    def test_invalid_json_is_inconclusive(self) -> None:
        verdict = _parse_response("not json at all", "g/m")
        assert verdict.verdict == "inconclusive"
        assert "unparseable" in verdict.feedback.lower()

    def test_reviewer_model_propagated(self) -> None:
        raw = json.dumps({"verdict": "approve", "feedback": "Fine", "issues": []})
        verdict = _parse_response(raw, "my/model")
        assert verdict.reviewer_model == "my/model"

    def test_unknown_verdict_is_inconclusive(self) -> None:
        raw = json.dumps({"verdict": "UNKNOWN", "feedback": "Hmm", "issues": []})
        verdict = _parse_response(raw, "g/m")
        assert verdict.verdict == "inconclusive"


# ---------------------------------------------------------------------------
# verify_with_cross_model (async)
# ---------------------------------------------------------------------------


class TestVerifyWithCrossModel:
    @pytest.mark.asyncio
    async def test_approve_path(self, tmp_path: Path) -> None:
        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True)
        diff_response = MagicMock(stdout="+print('hello')\n")
        approve_json = json.dumps({"verdict": "approve", "feedback": "Fine", "issues": []})

        with (
            patch("subprocess.run", return_value=diff_response),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(return_value=approve_json),
            ),
        ):
            verdict = await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        assert verdict.verdict == "approve"

    @pytest.mark.asyncio
    async def test_request_changes_path(self, tmp_path: Path) -> None:
        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True)
        diff_response = MagicMock(stdout="+dangerous_code()\n")
        reject_json = json.dumps(
            {
                "verdict": "request_changes",
                "feedback": "Dangerous call.",
                "issues": ["Unvalidated input"],
            }
        )

        with (
            patch("subprocess.run", return_value=diff_response),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(return_value=reject_json),
            ),
        ):
            verdict = await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        assert verdict.verdict == "request_changes"
        assert verdict.issues == ["Unvalidated input"]

    @pytest.mark.asyncio
    async def test_llm_failure_is_inconclusive(self, tmp_path: Path) -> None:
        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True)
        diff_response = MagicMock(stdout="+x\n")

        with (
            patch("subprocess.run", return_value=diff_response),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(side_effect=RuntimeError("API down")),
            ),
        ):
            verdict = await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        assert verdict.verdict == "inconclusive"
        assert verdict.inconclusive_reason == "runner-died-before-output"
        assert "failed" in verdict.feedback.lower()

    @pytest.mark.asyncio
    async def test_diff_truncated_at_max_chars(self, tmp_path: Path) -> None:
        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True, max_diff_chars=50)
        long_diff = "+" + "x" * 200
        diff_response = MagicMock(stdout=long_diff)
        approve_json = json.dumps({"verdict": "approve", "feedback": "OK", "issues": []})

        captured_prompt: list[str] = []

        async def fake_llm(prompt: str, **kwargs: object) -> str:
            await asyncio.sleep(0)  # Async interface requirement
            captured_prompt.append(prompt)
            return approve_json

        with (
            patch("subprocess.run", return_value=diff_response),
            patch("bernstein.core.quality.cross_model_verifier.call_llm", new=fake_llm),
        ):
            await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        assert "(truncated)" in captured_prompt[0]

    @pytest.mark.asyncio
    async def test_reviewer_model_in_verdict(self, tmp_path: Path) -> None:
        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True, reviewer_model="openai/gpt-5.4-mini")
        diff_response = MagicMock(stdout="+x\n")
        approve_json = json.dumps({"verdict": "approve", "feedback": "OK", "issues": []})

        with (
            patch("subprocess.run", return_value=diff_response),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(return_value=approve_json),
            ),
        ):
            verdict = await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        assert verdict.reviewer_model == "openai/gpt-5.4-mini"


# ---------------------------------------------------------------------------
# A review that did not take place
# ---------------------------------------------------------------------------

_APPROVE = json.dumps({"verdict": "approve", "feedback": "OK", "issues": []})


class TestReviewThatDidNotHappen:
    """A failed call or an unreadable reply is never an approval."""

    @staticmethod
    async def _verify(tmp_path: Path, llm: AsyncMock) -> CrossModelVerdict:
        with (
            patch("subprocess.run", return_value=MagicMock(stdout="+x\n")),
            patch("bernstein.core.quality.cross_model_verifier.call_llm", new=llm),
        ):
            return await verify_with_cross_model(_make_task(), tmp_path, "claude-sonnet", CrossModelVerifierConfig())

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("401 rejected key"),
            ValueError("OPENROUTER_API_KEY is not set"),
            TimeoutError("too slow"),
            OSError("connection reset"),
        ],
        ids=["rejected-key", "missing-key", "timeout", "os"],
    )
    async def test_failed_call(self, tmp_path: Path, exc: Exception) -> None:
        verdict = await self._verify(tmp_path, AsyncMock(side_effect=exc))

        assert verdict.verdict == "inconclusive"
        assert verdict.inconclusive_reason == "runner-died-before-output"
        assert verdict.issues == []
        assert verdict.reviewer_model
        assert verdict.writer_model == "claude-sonnet"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw",
        ["", "not json", '[{"verdict": "approve"}]', '{"feedback": "no verdict"}', '{"verdict": "maybe"}'],
        ids=["empty", "prose", "list", "missing", "unknown"],
    )
    async def test_unreadable_reply(self, tmp_path: Path, raw: str) -> None:
        verdict = await self._verify(tmp_path, AsyncMock(return_value=raw))

        assert verdict.verdict == "inconclusive"
        assert verdict.inconclusive_reason == "evidence-unreadable"
        assert "no review took place" in verdict.feedback

    @pytest.mark.asyncio
    async def test_cut_off_reply_says_so(self, tmp_path: Path) -> None:
        raw = '{"verdict": "request_changes", "issues": ["the lock is never rel'

        verdict = await self._verify(tmp_path, AsyncMock(return_value=raw))

        assert verdict.verdict == "inconclusive"
        assert "cut off" in verdict.feedback

    @pytest.mark.asyncio
    async def test_unreadable_reply_is_not_cached(self, tmp_path: Path) -> None:
        llm = AsyncMock(side_effect=["not json", _APPROVE])

        assert (await self._verify(tmp_path, llm)).verdict == "inconclusive"
        assert (await self._verify(tmp_path, llm)).verdict == "approve"
        assert llm.await_count == 2

    @pytest.mark.asyncio
    async def test_readable_reply_is_still_cached(self, tmp_path: Path) -> None:
        llm = AsyncMock(return_value=_APPROVE)

        assert (await self._verify(tmp_path, llm)).verdict == "approve"
        assert (await self._verify(tmp_path, llm)).verdict == "approve"
        assert llm.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("llm", "samples"),
        [
            ({"side_effect": RuntimeError("down")}, 0),
            ({"return_value": "not json"}, 0),
            ({"return_value": _APPROVE}, 1),
        ],
        ids=["failed-call", "unreadable", "approve"],
    )
    async def test_only_a_real_review_is_a_rework_sample(
        self, tmp_path: Path, llm: dict[str, object], samples: int
    ) -> None:
        await self._verify(tmp_path, AsyncMock(**llm))

        shards = list((tmp_path / ".sdd" / "runtime" / "rework").glob("*.jsonl"))
        assert sum(len(s.read_text(encoding="utf-8").splitlines()) for s in shards) == samples


# ---------------------------------------------------------------------------
# run_cross_model_verification_sync
# ---------------------------------------------------------------------------


class TestRunCrossModelVerificationSync:
    def test_sync_wrapper_returns_verdict(self, tmp_path: Path) -> None:
        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True)
        diff_response = MagicMock(stdout="+x\n")
        approve_json = json.dumps({"verdict": "approve", "feedback": "OK", "issues": []})

        with (
            patch("subprocess.run", return_value=diff_response),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(return_value=approve_json),
            ),
        ):
            verdict = run_cross_model_verification_sync(task, tmp_path, "claude-sonnet", config)

        assert isinstance(verdict, CrossModelVerdict)
        assert verdict.verdict == "approve"


# ---------------------------------------------------------------------------
# _build_prompt
# ---------------------------------------------------------------------------


class TestBuildPrompt:
    def test_contains_task_title(self) -> None:
        task = _make_task(title="My special task")
        prompt = _build_prompt(task, "diff content")
        assert "My special task" in prompt

    def test_contains_diff(self) -> None:
        task = _make_task()
        prompt = _build_prompt(task, "+added line\n-removed line")
        assert "+added line" in prompt

    def test_description_truncated_to_2000(self) -> None:
        # Description with a long unique tail
        tail = "ZZZTRUNCATIONMARKER" * 100  # distinctive, won't appear in template
        long_desc = "A" * 2000 + tail
        task = _make_task(description=long_desc)
        prompt = _build_prompt(task, "diff")
        assert "A" * 2000 in prompt
        assert "ZZZTRUNCATIONMARKER" not in prompt

    def test_prompt_includes_style_check(self) -> None:
        task = _make_task()
        prompt = _build_prompt(task, "diff")
        assert "Style" in prompt or "style" in prompt

    def test_prompt_includes_scope_check(self) -> None:
        task = _make_task()
        prompt = _build_prompt(task, "diff")
        assert "Scope" in prompt or "scope" in prompt


# ---------------------------------------------------------------------------
# CrossModelVerifierConfig defaults
# ---------------------------------------------------------------------------


class TestCrossModelVerifierConfigDefaults:
    def test_enabled_by_default(self) -> None:
        config = CrossModelVerifierConfig()
        assert config.enabled is True

    def test_can_disable_explicitly(self) -> None:
        config = CrossModelVerifierConfig(enabled=False)
        assert config.enabled is False

    def test_voting_config_defaults_to_none(self) -> None:
        config = CrossModelVerifierConfig()
        assert config.voting_config is None


# ---------------------------------------------------------------------------
# Convention wiring tests
# ---------------------------------------------------------------------------


class TestConventionWiring:
    @pytest.mark.asyncio
    async def test_request_changes_files_convention_receipt(self, tmp_path: Path) -> None:
        """When verify_with_cross_model returns request_changes with issues, file_review_correction() is called."""

        # Initialize git repo in tmp_path so file_review_finding can get HEAD commit
        (tmp_path / "placeholder.txt").write_text("placeholder\n", encoding="utf-8")
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=tmp_path, check=True, capture_output=True)

        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True)
        diff_response = MagicMock(stdout="+dangerous_code()\n")
        reject_json = json.dumps(
            {
                "verdict": "request_changes",
                "feedback": "Dangerous call.",
                "issues": ["Unvalidated input", "Hardcoded secret"],
            }
        )

        with (
            patch("subprocess.run", return_value=diff_response),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(return_value=reject_json),
            ),
            patch("bernstein.core.quality.cross_model_verifier.file_review_finding") as mock_file_review_finding,
        ):
            verdict = await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        assert verdict.verdict == "request_changes"
        assert verdict.issues == ["Unvalidated input", "Hardcoded secret"]
        # file_review_finding should be called once per issue
        assert mock_file_review_finding.call_count == 2
        mock_file_review_finding.assert_any_call(
            sdd_dir=tmp_path / ".sdd",
            workdir=tmp_path,
            task_id=task.id,
            issue_text="Unvalidated input",
            owned_files=task.owned_files,
            decided_by=REVIEWER_MODEL_GEMINI,
        )
        mock_file_review_finding.assert_any_call(
            sdd_dir=tmp_path / ".sdd",
            workdir=tmp_path,
            task_id=task.id,
            issue_text="Hardcoded secret",
            owned_files=task.owned_files,
            decided_by=REVIEWER_MODEL_GEMINI,
        )

    @pytest.mark.asyncio
    async def test_approve_does_not_file(self, tmp_path: Path) -> None:
        """When verify_with_cross_model returns approve, no convention receipts are filed."""

        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True)
        diff_response = MagicMock(stdout="+print('hello')\n")
        approve_json = json.dumps({"verdict": "approve", "feedback": "Fine", "issues": []})

        with (
            patch("subprocess.run", return_value=diff_response),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(return_value=approve_json),
            ),
            patch(
                "bernstein.core.knowledge.conventions.file_review_finding",
            ) as mock_file_review_finding,
        ):
            verdict = await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        assert verdict.verdict == "approve"
        mock_file_review_finding.assert_not_called()

    @pytest.mark.asyncio
    async def test_active_conventions_injected_into_prompt(self, tmp_path: Path) -> None:
        """When active conventions exist, they appear in the review prompt."""
        from bernstein.core.knowledge.conventions import (
            file_review_correction,
        )

        # Pre-file a convention receipt
        sdd_dir = tmp_path / ".sdd"
        sdd_dir.mkdir(parents=True)
        src_file = tmp_path / "src" / "api.py"
        src_file.parent.mkdir(parents=True)
        src_file.write_text("def handle_request(): pass\n", encoding="utf-8")

        file_review_correction(
            sdd_dir=sdd_dir,
            workdir=tmp_path,
            rule_text="Always validate request payloads before dispatching",
            subject_path="src/api.py",
            base_commit_sha="1111222233334444555566667777888899990000",
            filing_finding_id="review-pr-42",
            decided_by="reviewer-bob",
        )

        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True)
        approve_json = json.dumps({"verdict": "approve", "feedback": "OK", "issues": []})

        diff_response = MagicMock(stdout="+code\n")
        captured_prompt: list[str] = []

        async def fake_llm(prompt: str, **kwargs: object) -> str:
            captured_prompt.append(prompt)
            return approve_json

        with (
            patch("subprocess.run", return_value=diff_response),
            patch("bernstein.core.cross_model_verifier.call_llm", new=fake_llm),
        ):
            await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        prompt = captured_prompt[0]
        assert "## Active conventions" in prompt
        assert "Always validate request payloads before dispatching" in prompt
        assert "file: src/api.py" in prompt
        assert "version: 1" in prompt

    @pytest.mark.asyncio
    async def test_filing_failure_does_not_break_review(self, tmp_path: Path) -> None:
        """If git fails in file_review_finding, the review verdict is still returned."""
        task = _make_task()
        config = CrossModelVerifierConfig(enabled=True)
        reject_json = json.dumps(
            {
                "verdict": "request_changes",
                "feedback": "Issue found",
                "issues": ["Some issue"],
            }
        )

        with (
            patch("subprocess.run", side_effect=OSError("git not available")),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(return_value=reject_json),
            ),
        ):
            verdict = await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        # Even though convention filing failed, we still got the verdict
        assert verdict.verdict == "request_changes"
        assert verdict.issues == ["Some issue"]


# ---------------------------------------------------------------------------
# Multi-voter path (voting_config set)
# ---------------------------------------------------------------------------


class TestMultiVoterVerification:
    @pytest.mark.asyncio
    async def test_quorum_2_of_2_both_approve(self, tmp_path: Path) -> None:
        from bernstein.core.voting import VotingConfig, VotingStrategy

        task = _make_task()
        voting_cfg = VotingConfig(strategy=VotingStrategy.QUORUM, quorum_k=2, quorum_n=2)
        config = CrossModelVerifierConfig(voting_config=voting_cfg)

        diff_response = MagicMock(stdout="+code\n")
        approve_json = json.dumps({"verdict": "approve", "feedback": "OK", "confidence": 0.9})

        with (
            patch("subprocess.run", return_value=diff_response),
            patch("bernstein.core.communication.voting.call_llm", new=AsyncMock(return_value=approve_json)),
        ):
            verdict = await verify_with_cross_model(
                task,
                tmp_path,
                "claude-sonnet",
                config,
                voter_models=["google/gemini-flash-1.5", "anthropic/claude-haiku-4-5-20251001"],
            )

        assert verdict.verdict == "approve"

    @pytest.mark.asyncio
    async def test_quorum_2_of_2_one_reject_fails(self, tmp_path: Path) -> None:
        from bernstein.core.voting import VotingConfig, VotingStrategy

        task = _make_task()
        voting_cfg = VotingConfig(strategy=VotingStrategy.QUORUM, quorum_k=2, quorum_n=2)
        config = CrossModelVerifierConfig(voting_config=voting_cfg)

        diff_response = MagicMock(stdout="+code\n")
        approve_json = json.dumps({"verdict": "approve", "feedback": "OK", "confidence": 0.9})
        reject_json = json.dumps({"verdict": "request_changes", "feedback": "Bug", "confidence": 0.85})

        call_count = 0

        async def alternating_llm(*args: object, **kwargs: object) -> str:
            await asyncio.sleep(0)  # Async interface requirement
            nonlocal call_count
            call_count += 1
            return approve_json if call_count == 1 else reject_json

        with (
            patch("subprocess.run", return_value=diff_response),
            patch("bernstein.core.communication.voting.call_llm", new=alternating_llm),
        ):
            verdict = await verify_with_cross_model(
                task,
                tmp_path,
                "claude-sonnet",
                config,
                voter_models=["google/gemini-flash-1.5", "anthropic/claude-haiku-4-5-20251001"],
            )

        assert verdict.verdict == "request_changes"

    @pytest.mark.asyncio
    async def test_multi_voter_reviewer_model_is_all_voters(self, tmp_path: Path) -> None:
        from bernstein.core.voting import VotingConfig, VotingStrategy

        task = _make_task()
        voting_cfg = VotingConfig(strategy=VotingStrategy.QUORUM, quorum_k=1, quorum_n=2)
        config = CrossModelVerifierConfig(voting_config=voting_cfg)

        diff_response = MagicMock(stdout="+x\n")
        approve_json = json.dumps({"verdict": "approve", "feedback": "OK", "confidence": 0.9})

        with (
            patch("subprocess.run", return_value=diff_response),
            patch("bernstein.core.communication.voting.call_llm", new=AsyncMock(return_value=approve_json)),
        ):
            verdict = await verify_with_cross_model(
                task,
                tmp_path,
                "claude-sonnet",
                config,
                voter_models=["m1", "m2"],
            )

        assert "m1" in verdict.reviewer_model
        assert "m2" in verdict.reviewer_model

    @pytest.mark.asyncio
    async def test_no_voter_models_falls_back_to_single_reviewer(self, tmp_path: Path) -> None:
        """voting_config set but no voter_models → single-reviewer fallback."""
        from bernstein.core.voting import VotingConfig, VotingStrategy

        task = _make_task()
        voting_cfg = VotingConfig(strategy=VotingStrategy.QUORUM, quorum_k=2, quorum_n=2)
        config = CrossModelVerifierConfig(voting_config=voting_cfg)

        diff_response = MagicMock(stdout="+x\n")
        approve_json = json.dumps({"verdict": "approve", "feedback": "Fine", "issues": []})

        with (
            patch("subprocess.run", return_value=diff_response),
            patch(
                "bernstein.core.cross_model_verifier.call_llm",
                new=AsyncMock(return_value=approve_json),
            ),
        ):
            verdict = await verify_with_cross_model(task, tmp_path, "claude-sonnet", config)

        assert verdict.verdict == "approve"
