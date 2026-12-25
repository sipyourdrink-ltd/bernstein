"""Compute the main-branch full-suite red-rate for the Trunk Health SLO gate.

Ports the inline shell logic from `.github/workflows/trunk-health-slo.yml`
into a testable Python script. Fixes the population sampling by querying
the CI workflow's own runs endpoint, scores only runs that passed or failed,
takes the newest of those up to a maximum age, and enforces a minimum
sample size before toggling the marker.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# Full-suite runs start only when main has moved: 2-3 a day on average, and never
# more than 9 in 24 hours between October and December 2026. A 24-hour window
# that needed 10 of them reached no verdict in that period, so the sample is the
# newest MAX_SAMPLE_SIZE completed runs, none older than the lookback, and
# MIN_SAMPLE_SIZE of them are enough to judge.
MAX_SAMPLE_SIZE = 10
MIN_SAMPLE_SIZE = 5
DEFAULT_LOOKBACK_HOURS = 96

# A marker needs more than one red run behind it, and they must be the newest
# ones.
#
# At these sample sizes a single failure already crosses the default 5%
# threshold, so one infra flake - a timed-out docker probe, a runner that never
# picked the job up - would fail the gate on every PR. Counting two red runs
# anywhere in the sample is not enough either: the sample spans days, so one
# flake today would combine with a defect that was fixed days ago. A trunk that
# is actually red fails again on the next run.
MIN_RED_STREAK = 2

_RED = ("failure", "timed_out")
# Every other conclusion (cancelled, skipped, startup_failure, action_required,
# neutral, stale, or none yet) says nothing about the code on main.
_VERDICTS = ("success", *_RED)

# A scheduled gate that blocks on a socket holds the runner until the job
# timeout kills it, which reads as an infrastructure outage rather than as
# the network call it actually is.
_HTTP_TIMEOUT_S = 30


def fetch_ci_runs(repo: str, token: str, since: datetime) -> list[dict]:
    """Fetch cadenced full-suite CI runs on main since the given timestamp."""
    since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    runs: list[dict] = []
    page = 1

    while True:
        # Use the API's created parameter to avoid truncating the time window
        params = {
            "branch": "main",
            "event": "workflow_dispatch",
            "per_page": "100",
            "created": f">={since_iso}",
            "page": str(page),
        }
        url = f"https://api.github.com/repos/{repo}/actions/workflows/ci.yml/runs?{urlencode(params)}"
        req = Request(url, headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"})

        with urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:
            data = json.load(resp)

        page_runs = data.get("workflow_runs", [])
        if not page_runs:
            break

        runs.extend(page_runs)

        # If we got fewer than 100 runs, we've reached the end
        if len(page_runs) < 100:
            break

        page += 1

    return runs


def newest_verdicts(runs: list[dict]) -> list[dict]:
    """The newest ``MAX_SAMPLE_SIZE`` runs that reached a verdict, newest first."""
    completed = [r for r in runs if r.get("conclusion") in _VERDICTS]
    completed.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return completed[:MAX_SAMPLE_SIZE]


def score_runs(runs: list[dict]) -> tuple[int, int, int]:
    """Score the runs, returning (total, red, red_pct).

    Only runs that passed or failed count, in the numerator and the
    denominator alike.
    """
    valid_runs = [r for r in runs if r.get("conclusion") in _VERDICTS]
    total = len(valid_runs)
    red = sum(1 for r in valid_runs if r.get("conclusion") in _RED)
    red_pct = (red * 100) // total if total > 0 else 0
    return total, red, red_pct


def newest_red_streak(runs: list[dict]) -> int:
    """How many of the newest completed CI runs on main failed in a row.

    Zero means the newest one passed. The red rate is a property of the whole
    sample, so it stays over threshold long after main itself recovers. On
    2026-08-26 two infrastructure failures (a contended docker probe and a macOS
    runner that could not download its actions) kept the gate failing while
    main's own newest run was green. The andon exists to flag a broken main,
    and this is the question that actually answers.
    """
    streak = 0
    for run in newest_verdicts(runs):
        if run.get("conclusion") not in _RED:
            break
        streak += 1
    return streak


def rerun_pending(runs: list[dict]) -> bool:
    """Whether a re-run newer than every verdict is still unfinished.

    A run being re-run reports no conclusion, so its earlier verdict, which
    may have been a failure, is missing from the sample until it finishes.
    """
    for run in sorted(runs, key=lambda r: str(r.get("created_at", "")), reverse=True):
        if run.get("conclusion") in _VERDICTS:
            return False
        if run.get("conclusion") is None and run.get("run_attempt", 1) > 1:
            return True
    return False


def trunk_is_healthy(total: int, red_pct: int, threshold_pct: int, *, red_streak: int) -> bool:
    """Whether this sample shows a healthy trunk.

    Not the opposite of ``marker_should_open``: a thin sample shows nothing,
    and one red run at the newest end is neither healthy nor a reason to open
    the marker.
    """
    return total >= MIN_SAMPLE_SIZE and red_streak == 0 and red_pct < threshold_pct


def marker_should_open(total: int, red_pct: int, threshold_pct: int, *, red_streak: int) -> bool:
    """Whether this sample justifies opening the marker.

    Kept as its own function because the andon decision is the only thing
    this script does that anyone has to trust, and an expression inlined in
    ``main`` is reachable only by driving argv and the network.

    ``red_streak`` is also the release condition: a rate-only gate keeps failing
    for the rest of the window after the trunk is fixed, including on the
    hotfix that fixed it.
    """
    if total < MIN_SAMPLE_SIZE:
        return False
    return red_streak >= MIN_RED_STREAK and red_pct >= threshold_pct


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--threshold-pct", type=int, default=5)
    parser.add_argument("--lookback-hours", type=int, default=DEFAULT_LOOKBACK_HOURS)
    args = parser.parse_args()

    # Read token from environment to avoid exposing it in argv
    token = os.environ.get("GH_TOKEN")
    if not token:
        print("Error: GH_TOKEN environment variable not set.", file=sys.stderr)
        sys.exit(1)

    since = datetime.now(UTC) - timedelta(hours=args.lookback_hours)
    fetched = fetch_ci_runs(args.repo, token, since)
    runs = newest_verdicts(fetched)
    total, red, red_pct = score_runs(runs)

    insufficient = total < MIN_SAMPLE_SIZE
    red_streak = newest_red_streak(runs)
    unstable = marker_should_open(total, red_pct, args.threshold_pct, red_streak=red_streak)
    pending = rerun_pending(fetched)
    healthy = not pending and trunk_is_healthy(total, red_pct, args.threshold_pct, red_streak=red_streak)
    # An open marker stays open while a re-run hides a verdict, and when a
    # shortened window is too thin to overrule what the normal one measured.
    keep_marker = pending or (insufficient and args.lookback_hours < DEFAULT_LOOKBACK_HOURS)

    # Output for GitHub Actions
    github_output = os.environ.get("GITHUB_OUTPUT")
    output_lines = [
        f"total={total}",
        f"red={red}",
        f"red_pct={red_pct}",
        f"red_streak={red_streak}",
        f"min_sample={MIN_SAMPLE_SIZE}",
        f"healthy={str(healthy).lower()}",
        f"unstable={str(unstable).lower()}",
        f"insufficient_sample={str(insufficient).lower()}",
        f"rerun_pending={str(pending).lower()}",
        f"keep_marker={str(keep_marker).lower()}",
    ]

    if github_output:
        with open(github_output, "a", encoding="utf-8") as f:
            f.write("\n".join(output_lines) + "\n")
    else:
        print("\n".join(output_lines))


if __name__ == "__main__":
    main()
