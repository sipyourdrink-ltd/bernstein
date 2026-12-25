import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import pytest
from scripts import trunk_health_slo
from scripts.trunk_health_slo import (
    MAX_SAMPLE_SIZE,
    MIN_SAMPLE_SIZE,
    marker_should_open,
    newest_red_streak,
    newest_verdicts,
    score_runs,
)


def test_score_runs_counts_only_failures():
    runs = [
        {"conclusion": "success"},
        {"conclusion": "failure"},
        {"conclusion": "timed_out"},
        {"conclusion": "success"},
        {"conclusion": "cancelled"},  # excluded
        {"conclusion": "skipped"},  # excluded
        {"conclusion": None},  # excluded (in-progress)
    ]
    total, red, red_pct = score_runs(runs)
    # 7 input, 3 excluded -> 4 total
    # 2 red (failure, timed_out)
    # 2/4 = 50%
    assert total == 4
    assert red == 2
    assert red_pct == 50


def test_score_runs_empty():
    runs = []
    total, red, red_pct = score_runs(runs)
    assert total == 0
    assert red == 0
    assert red_pct == 0


def test_score_runs_all_success():
    runs = [
        {"conclusion": "success"},
        {"conclusion": "success"},
    ]
    total, red, red_pct = score_runs(runs)
    assert total == 2
    assert red == 0
    assert red_pct == 0


def test_score_runs_integer_floor():
    # 1 red out of 3 total = 33.33% -> should floor to 33%
    runs = [
        {"conclusion": "failure"},
        {"conclusion": "success"},
        {"conclusion": "success"},
    ]
    total, red, red_pct = score_runs(runs)
    assert total == 3
    assert red == 1
    assert red_pct == 33


def test_insufficient_sample_boundary():
    # MIN_SAMPLE_SIZE - 1 should be insufficient (handled by main, but test the score)
    runs = [{"conclusion": "success"} for _ in range(MIN_SAMPLE_SIZE - 1)]
    total, red, red_pct = score_runs(runs)
    assert total == MIN_SAMPLE_SIZE - 1
    assert red == 0
    assert red_pct == 0


class _FakeResponse:
    """Minimal stand-in for the object `urlopen` yields."""

    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode()

    def read(self, *args: object) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _page(n: int) -> dict:
    return {"workflow_runs": [{"conclusion": "success"} for _ in range(n)]}


def test_fetch_paginates_until_a_short_page() -> None:
    """A window wider than one page must not be silently truncated at 100 runs."""
    pages = [_page(100), _page(100), _page(7)]
    calls: list[str] = []

    def _fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        return _FakeResponse(pages[len(calls) - 1])

    with patch.object(trunk_health_slo, "urlopen", _fake_urlopen):
        runs = trunk_health_slo.fetch_ci_runs("o/r", "t", datetime(2026, 8, 20, tzinfo=UTC))

    assert len(runs) == 207
    assert len(calls) == 3
    assert [f"page={n}" in c for n, c in zip((1, 2, 3), calls, strict=True)] == [True, True, True]


def test_fetch_stops_on_an_empty_page() -> None:
    """An exactly-100-run final page is followed by an empty one, not an endless loop."""
    pages = [_page(100), _page(0)]
    calls: list[str] = []

    def _fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        return _FakeResponse(pages[len(calls) - 1])

    with patch.object(trunk_health_slo, "urlopen", _fake_urlopen):
        runs = trunk_health_slo.fetch_ci_runs("o/r", "t", datetime(2026, 8, 20, tzinfo=UTC))

    assert len(runs) == 100
    assert len(calls) == 2


def test_fetch_bounds_the_window_server_side_on_the_ci_workflow() -> None:
    """The time window is a query parameter, so the 100-run page cap cannot clip it."""
    captured: list[str] = []

    def _fake_urlopen(req, timeout=None):
        captured.append(req.full_url)
        return _FakeResponse(_page(1))

    with patch.object(trunk_health_slo, "urlopen", _fake_urlopen):
        trunk_health_slo.fetch_ci_runs("o/r", "t", datetime(2026, 8, 20, 3, 4, 5, tzinfo=UTC))

    url = captured[0]
    assert "/actions/workflows/ci.yml/runs?" in url
    assert quote(">=2026-08-20T03:04:05Z", safe="") in url
    assert "branch=main" in url
    assert "event=workflow_dispatch" in url


def test_fetch_passes_a_timeout() -> None:
    """A hung socket must fail the step, not hold the runner to its job timeout."""
    seen: list[object] = []

    def _fake_urlopen(req, timeout=None):
        seen.append(timeout)
        return _FakeResponse(_page(0))

    with patch.object(trunk_health_slo, "urlopen", _fake_urlopen):
        trunk_health_slo.fetch_ci_runs("o/r", "t", datetime(2026, 8, 20, tzinfo=UTC))

    assert seen == [trunk_health_slo._HTTP_TIMEOUT_S]


# ---------------------------------------------------------------------------
# The andon decision
# ---------------------------------------------------------------------------


def test_one_red_run_does_not_hold_the_repo() -> None:
    """The incident this guard exists for.

    A `docker compose version` probe timed out on a contended runner, the
    resulting single red run scored 1/19 = 5.26%, and the 5% threshold
    opened a marker that held every merge in the repo until it aged out of
    the 24h window. At these sample sizes a percentage threshold below
    1/MIN_SAMPLE_SIZE is a zero-tolerance gate wearing a rate's clothes.
    """
    assert marker_should_open(total=19, red_pct=5, threshold_pct=5, red_streak=1) is False


def test_a_second_red_run_does_hold_the_repo() -> None:
    """Positive control: the gate must still fire on a trunk that is red.

    Without this the test above is satisfied by a function that never opens
    a marker at all.
    """
    assert marker_should_open(total=19, red_pct=10, threshold_pct=5, red_streak=2) is True


def test_reds_under_the_threshold_do_not_hold_the_repo() -> None:
    """Two reds are necessary, not sufficient - the rate still has to cross."""
    assert marker_should_open(total=100, red_pct=2, threshold_pct=5, red_streak=2) is False


def test_a_thin_sample_never_holds_the_repo() -> None:
    """Below MIN_SAMPLE_SIZE there is no rate to speak of."""
    assert (
        marker_should_open(
            total=MIN_SAMPLE_SIZE - 1,
            red_pct=100,
            threshold_pct=5,
            red_streak=MIN_SAMPLE_SIZE - 1,
        )
        is False
    )


def _run(conclusion: str, created_at: str) -> dict[str, str]:
    return {"conclusion": conclusion, "created_at": created_at}


def test_latest_verdict_is_the_newest_completed_run() -> None:
    runs = [
        _run("success", "2026-08-26T20:00:00Z"),
        _run("failure", "2026-08-26T11:00:00Z"),
        _run("cancelled", "2026-08-26T21:00:00Z"),
    ]
    assert newest_red_streak(runs) == 0


def test_latest_verdict_reads_red_when_the_newest_completed_run_failed() -> None:
    runs = [
        _run("failure", "2026-08-26T20:00:00Z"),
        _run("success", "2026-08-26T11:00:00Z"),
    ]
    assert newest_red_streak(runs) == 1


def test_marker_stays_shut_when_trunk_is_green_again() -> None:
    """Two infrastructure failures held every merge in the repository for a
    full day while main itself was green: the rate alone latches on history.
    The andon exists to stop merges piling onto a broken main, so a main whose
    newest run is green releases it.
    """
    assert marker_should_open(total=27, red_pct=7, threshold_pct=5, red_streak=0) is False


def test_marker_opens_when_the_rate_is_over_and_trunk_is_red_now() -> None:
    assert marker_should_open(total=27, red_pct=7, threshold_pct=5, red_streak=2) is True


# ---------------------------------------------------------------------------
# The verdict, end to end, on recorded run histories
# ---------------------------------------------------------------------------


def _history(verdicts: str) -> list[dict[str, str]]:
    """Runs one hour apart, oldest first: ``R`` failed, ``.`` passed, ``c`` cancelled."""
    conclusions = {"R": "failure", ".": "success", "c": "cancelled"}
    return [_run(conclusions[v], f"2026-11-{1 + i // 24:02d}T{i % 24:02d}:00:00Z") for i, v in enumerate(verdicts)]


def _outputs(runs: list[dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    output = tmp_path / "github-output.txt"
    monkeypatch.setattr(trunk_health_slo, "fetch_ci_runs", lambda *a, **k: runs)
    monkeypatch.setenv("GH_TOKEN", "unused")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["trunk_health_slo.py", "--repo", "acme/widgets"])
    trunk_health_slo.main()
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


def _verdict(outputs: dict[str, str]) -> str:
    if outputs["insufficient_sample"] == "true":
        return "undecided"
    if outputs["unstable"] == "true":
        return "hold"
    return "healthy" if outputs["healthy"] == "true" else "red, not held"


@pytest.mark.parametrize(
    ("verdicts", "expected"),
    [
        pytest.param("RRRRRRR", "hold", id="2026-11-15-window-seven-of-seven-red"),
        pytest.param("..RRRRRRRR", "hold", id="2026-11-15-newest-ten"),
        pytest.param("RRRRR.R", "red, not held", id="2026-12-24-window-six-of-seven-red"),
        pytest.param(".RRRRRRR.R", "red, not held", id="2026-12-24-newest-ten"),
        pytest.param("." * 17 + "R", "red, not held", id="issue-4590-one-flaky-run"),
        pytest.param("RRR.....R", "red, not held", id="flake-after-a-repaired-defect"),
        pytest.param("RRRRRR.", "red, not held", id="recovered-releases-the-hold"),
        pytest.param("RR" + "." * 10, "healthy", id="old-reds-leave-the-sample"),
        pytest.param(".....", "healthy", id="five-green-runs"),
        pytest.param("....", "undecided", id="four-green-runs"),
        pytest.param("RRRR", "undecided", id="four-red-runs"),
        pytest.param("....cccc", "undecided", id="cancelled-runs-do-not-fill-the-sample"),
        pytest.param("", "undecided", id="no-runs"),
    ],
)
def test_the_verdict_on_a_run_history(
    verdicts: str, expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _verdict(_outputs(_history(verdicts), tmp_path, monkeypatch)) == expected


def test_the_sample_is_the_newest_verdicts_in_any_input_order() -> None:
    runs = _history("R" * 3 + "." * MAX_SAMPLE_SIZE + "c")
    for order in (runs, runs[::-1]):
        sample = newest_verdicts(order)
        assert len(sample) == MAX_SAMPLE_SIZE
        assert {r["conclusion"] for r in sample} == {"success"}


def test_the_default_window_spans_enough_days_to_fill_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main gets 2-3 full runs a day; at 2.5 the window must hold a full sample."""
    asked: list[datetime] = []

    def _fetch(repo: str, token: str, since: datetime) -> list[dict[str, str]]:
        asked.append(since)
        return []

    monkeypatch.setattr(trunk_health_slo, "fetch_ci_runs", _fetch)
    monkeypatch.setenv("GH_TOKEN", "unused")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github-output.txt"))
    monkeypatch.setattr(sys, "argv", ["trunk_health_slo.py", "--repo", "acme/widgets"])
    trunk_health_slo.main()

    days = (datetime.now(UTC) - asked[0]).total_seconds() / 86400
    assert 2.5 * days >= MAX_SAMPLE_SIZE


@pytest.mark.parametrize("conclusion", ["startup_failure", "action_required", "neutral", "stale"])
def test_a_run_that_neither_passed_nor_failed_is_not_a_verdict(conclusion: str) -> None:
    """It is no evidence of a healthy trunk and does not end a red streak."""
    older = [_run("failure", "2026-11-01T01:00:00Z"), _run("failure", "2026-11-01T02:00:00Z")]
    runs = [*older, _run(conclusion, "2026-11-01T03:00:00Z")]

    assert newest_red_streak(runs) == 2
    assert score_runs(runs) == (2, 2, 100)
    assert score_runs([_run(conclusion, "2026-11-01T03:00:00Z")] * MIN_SAMPLE_SIZE) == (0, 0, 0)
