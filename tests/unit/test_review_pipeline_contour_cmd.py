"""CLI wiring for the fix-until-green contour (issue #4481).

The loop lives in :mod:`bernstein.core.quality.review_pipeline.contour`; these
tests pin that the CLI only assembles its inputs and forwards the outcome's
exit code (AC1).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bernstein.cli.commands import review_pipeline_cmd
from bernstein.core.quality.review_pipeline import DiffSource
from bernstein.core.quality.review_pipeline.contour import CheckRollup, ContourResult, PassRecord

_PIPELINE_YAML = """version: 1
name: contour
stages:
  - name: s
    agents:
      - role: r
"""

_RULES = "## Guard\n\n- Do not flag the vendored parser.\n"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "review.yaml").write_text(_PIPELINE_YAML, encoding="utf-8")
    rules = tmp_path / ".bernstein" / "review-rules.md"
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text(_RULES, encoding="utf-8")
    return tmp_path


def _stub_contour(monkeypatch: pytest.MonkeyPatch, result: ContourResult) -> dict[str, Any]:
    """Stub every collaborator that would touch GitHub or the install identity."""
    seen: dict[str, Any] = {}

    def _fake(pipeline: Any, **kwargs: Any) -> ContourResult:
        seen["pipeline"] = pipeline
        seen.update(kwargs)
        return result

    monkeypatch.setattr(review_pipeline_cmd, "run_review_contour", _fake)
    monkeypatch.setattr(
        review_pipeline_cmd,
        "gh_pr_view_json",
        lambda *_a, **_k: {"url": "https://github.com/acme/widget/pull/7", "body": "ticket"},
    )
    monkeypatch.setattr(review_pipeline_cmd, "receipt_emitter", lambda **_k: "emitter")
    return seen


def test_cli_returns_nonzero_when_the_contour_needs_an_operator(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = PassRecord(
        index=1,
        verdict="request_changes",
        checks_state="red",
        diff_hash="sha256:x",
        ruleset_digest="sha256:y",
    )
    seen = _stub_contour(
        monkeypatch,
        ContourResult(outcome="needs-operator", reason="max_passes=1 spent", passes=(record,)),
    )

    code = review_pipeline_cmd.run_review_pipeline_cli(
        pipeline_path=str(project / "review.yaml"),
        pr_number=7,
        validate_only=False,
        dry_run=False,
        workdir=str(project),
        until_checks_green=True,
        max_passes=1,
    )

    assert code == 1
    assert seen["max_passes"] == 1


def test_cli_hands_the_loaded_ruleset_to_the_contour(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _stub_contour(monkeypatch, ContourResult(outcome="approved", reason="", passes=()))

    code = review_pipeline_cmd.run_review_pipeline_cli(
        pipeline_path=str(project / "review.yaml"),
        pr_number=7,
        validate_only=False,
        dry_run=False,
        workdir=str(project),
        until_checks_green=True,
        max_passes=3,
    )

    assert code == 0
    assert [r.text for r in seen["ruleset"].guard_rules] == ["Do not flag the vendored parser."]


def test_cli_without_a_fix_command_supplies_no_fix_runner(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _stub_contour(monkeypatch, ContourResult(outcome="approved", reason="", passes=()))

    review_pipeline_cmd.run_review_pipeline_cli(
        pipeline_path=str(project / "review.yaml"),
        pr_number=7,
        validate_only=False,
        dry_run=False,
        workdir=str(project),
        fix=True,
        until_checks_green=True,
    )

    assert seen["fix_runner"] is None


def test_repo_slug_is_derived_from_the_pr_url_offline() -> None:
    assert review_pipeline_cmd._repo_slug("https://github.com/acme/widget/pull/42") == "acme/widget"
    assert review_pipeline_cmd._repo_slug("https://ghe.example.com/team/tool/pull/7") == "team/tool"
    assert review_pipeline_cmd._repo_slug("not-a-pr-url") == ""


def _down(*_args: Any, **_kwargs: Any) -> Any:
    async def caller(**_kw: object) -> str:
        raise RuntimeError("provider down")

    return caller


def test_cli_exits_nonzero_and_says_so_when_no_reviewer_answered(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        review_pipeline_cmd,
        "diff_from_pr",
        lambda *_a, **_k: DiffSource(title="t", description="d", diff="+x", pr_number=7),
    )
    monkeypatch.setattr("bernstein.core.quality.review_pipeline.runner._default_llm_caller", _down())

    code = review_pipeline_cmd.run_review_pipeline_cli(
        pipeline_path=str(project / "review.yaml"),
        pr_number=7,
        validate_only=False,
        dry_run=False,
        workdir=str(project),
    )

    out = capsys.readouterr().out
    assert code == 1
    assert "INCONCLUSIVE" in out
    assert "REQUEST CHANGES" not in out
    assert "APPROVE" not in out
    assert "runner-died-before-output" in out


def test_contour_receipt_for_an_outage_is_not_signed_as_an_approval(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real emitter, real pipeline, no reviewer reachable: the signed receipt says inconclusive."""
    signed: list[str] = []
    real_emitter = review_pipeline_cmd.receipt_emitter

    def _emitter(**kwargs: Any) -> Any:
        emit = real_emitter(**kwargs, hmac_key=b"k" * 32, timestamp=1)

        def _record(request: Any, /) -> str:
            signed.append(request.verdict)
            return emit(request)

        return _record

    monkeypatch.setattr(review_pipeline_cmd, "receipt_emitter", _emitter)
    monkeypatch.setattr(
        review_pipeline_cmd,
        "gh_pr_view_json",
        lambda *_a, **_k: {"url": "https://github.com/acme/widget/pull/7", "body": "ticket"},
    )
    monkeypatch.setattr(
        review_pipeline_cmd,
        "check_rollup_from_pr",
        lambda *_a, **_k: CheckRollup(state="green", checks=()),
    )
    monkeypatch.setattr(
        review_pipeline_cmd,
        "diff_from_pr",
        lambda *_a, **_k: DiffSource(title="t", description="d", diff="+x", pr_number=7),
    )
    monkeypatch.setattr("bernstein.core.quality.review_pipeline.runner._default_llm_caller", _down())

    code = review_pipeline_cmd.run_review_pipeline_cli(
        pipeline_path=str(project / "review.yaml"),
        pr_number=7,
        validate_only=False,
        dry_run=False,
        workdir=str(project),
        until_checks_green=True,
        max_passes=3,
    )

    assert code == 1
    assert signed == ["inconclusive"]
    written = "".join(
        p.read_text(encoding="utf-8", errors="replace") for p in (project / ".sdd").rglob("*.json*") if p.is_file()
    )
    assert "inconclusive" in written
    assert '"approve"' not in written
    out = capsys.readouterr().out
    assert "NEEDS OPERATOR" in out
    assert "request_changes" not in out


def test_contour_approval_names_the_reviewer_that_did_not_answer(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One of two reviewers is down and the stage needs only one: approved, but not silently."""
    (project / "review.yaml").write_text(
        """version: 1
name: contour
stages:
  - name: s
    aggregator:
      strategy: any
    agents:
      - role: lead
        model: up
      - role: security
        model: down
""",
        encoding="utf-8",
    )

    async def _caller(*, model: str, **_kwargs: Any) -> str:
        if model == "down":
            raise RuntimeError("provider down")
        return '{"verdict": "approve", "feedback": "ok", "issues": []}'

    monkeypatch.setattr(review_pipeline_cmd, "gh_pr_view_json", lambda *_a, **_k: {})
    monkeypatch.setattr(
        review_pipeline_cmd,
        "check_rollup_from_pr",
        lambda *_a, **_k: CheckRollup(state="green", checks=()),
    )
    monkeypatch.setattr(
        review_pipeline_cmd,
        "diff_from_pr",
        lambda *_a, **_k: DiffSource(title="t", description="d", diff="+x", pr_number=7),
    )
    monkeypatch.setattr("bernstein.core.quality.review_pipeline.runner._default_llm_caller", _caller)

    code = review_pipeline_cmd.run_review_pipeline_cli(
        pipeline_path=str(project / "review.yaml"),
        pr_number=7,
        validate_only=False,
        dry_run=False,
        workdir=str(project),
        until_checks_green=True,
        max_passes=3,
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "APPROVED" in out
    assert "Reviews that did not take place" in out
    assert "security (down)" in out
    assert "lead (up)" not in out
