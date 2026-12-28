"""Which claims the tick releases: a dead agent's at once, a live agent's only past its budget.

A dead agent's claim is released even when the task's retry is already queued.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import AgentSession, TaskStatus

from bernstein.core.orchestration.orchestrator import Orchestrator


def _orch(retried: set[str]) -> SimpleNamespace:
    """Orchestrator stand-in: no live agents, so every claim belongs to a dead one."""
    return SimpleNamespace(
        _task_to_session={},
        _agents={},
        _config=SimpleNamespace(server_url="http://server", stale_claim_timeout_s=900.0),
        _client=MagicMock(),
        _retried_task_ids=retried,
        _retry_or_fail_task=MagicMock(),
    )


def test_dead_claim_on_a_task_whose_retry_is_queued_is_failed_to_free_its_files(make_task: Any) -> None:
    """retry_or_fail_task skips a task it has already retried; the claim (and the files it
    owns, which block every other task on them) must still be released."""
    task = make_task(id="T-reopened", title="t", description="d", status=TaskStatus.CLAIMED)
    orch = _orch({"T-reopened"})

    with patch("bernstein.core.orchestration.orchestrator.fail_task") as fail:
        released = Orchestrator._release_stale_claims(orch, [task])

    assert released == 1
    orch._retry_or_fail_task.assert_not_called()
    fail.assert_called_once()
    assert fail.call_args.args[:3] == (orch._client, "http://server", "T-reopened")


def test_dead_claim_without_a_queued_retry_goes_through_the_retry_path(make_task: Any) -> None:
    task = make_task(id="T-first", title="t", description="d", status=TaskStatus.CLAIMED)
    orch = _orch(set())

    with patch("bernstein.core.orchestration.orchestrator.fail_task") as fail:
        released = Orchestrator._release_stale_claims(orch, [task])

    assert released == 1
    orch._retry_or_fail_task.assert_called_once()
    assert orch._retry_or_fail_task.call_args.args[0] == "T-first"
    fail.assert_not_called()


def _orch_with_live_agent(*, runtime_s: float, timeout_s: int | None) -> SimpleNamespace:
    """Orchestrator stand-in whose agent A-1 has held T-live since it was spawned."""
    orch = _orch(set())
    orch._config.max_agent_runtime_s = 1800
    orch._task_to_session = {"T-live": "A-1"}
    orch._agents = {
        "A-1": AgentSession(
            id="A-1",
            role="backend",
            status="working",
            task_ids=["T-live"],
            spawn_ts=time.time() - runtime_s,
            timeout_s=timeout_s,
        )
    }
    return orch


@pytest.mark.parametrize(
    ("runtime_s", "timeout_s"),
    [
        pytest.param(901, 1800, id="medium-task-past-the-claim-timeout"),
        pytest.param(3590, 3600, id="large-task-near-the-end-of-its-budget"),
        pytest.param(3603, 3600, id="budget-just-ended-and-the-reaper-may-extend-it"),
        pytest.param(901, None, id="run-wide-runtime-limit"),
    ],
)
def test_live_agent_keeps_its_claim_while_its_budget_lasts(
    make_task: Any, runtime_s: float, timeout_s: int | None
) -> None:
    task = make_task(id="T-live", title="t", description="d", status=TaskStatus.CLAIMED)
    task.claimed_at = time.time() - runtime_s
    orch = _orch_with_live_agent(runtime_s=runtime_s, timeout_s=timeout_s)

    with patch("bernstein.core.orchestration.orchestrator.fail_task") as fail:
        released = Orchestrator._release_stale_claims(orch, [task])

    assert released == 0
    fail.assert_not_called()
    orch._retry_or_fail_task.assert_not_called()


@pytest.mark.parametrize(
    ("claimed", "created", "runtime", "expected"),
    [
        (None, 0.0, 3_000, 0),  # No claim clock, no creation clock.
        (0.0, 0.0, 3_000, 0),
        (9_950.0, 0.0, 3_000, 0),  # Recent claim on a long-lived agent.
        (6_900.0, 0.0, 1_850, 0),  # The runtime grace period still applies.
        (6_900.0, 0.0, 3_000, 1),
        (None, 6_900.0, 3_000, 1),  # Legacy measured creation fallback.
    ],
)
def test_live_claim_requires_a_measured_age_and_expired_budget(
    make_task: Any, claimed: float | None, created: float, runtime: float, expected: int
) -> None:
    task = make_task(id="T-live", status=TaskStatus.CLAIMED)
    task.claimed_at, task.created_at = claimed, created
    orch = _orch_with_live_agent(runtime_s=runtime, timeout_s=1_800)
    orch._agents["A-1"].spawn_ts = 10_000.0 - runtime
    with (
        patch("bernstein.core.orchestration.orchestrator.time.time", return_value=10_000.0),
        patch("bernstein.core.orchestration.orchestrator.fail_task") as fail,
    ):
        assert Orchestrator._release_stale_claims(orch, [task]) == expected
    assert fail.call_count == expected
    orch._retry_or_fail_task.assert_not_called()


def test_unknown_clock_does_not_keep_a_confirmed_dead_claim(make_task: Any) -> None:
    task = make_task(id="T-live", status=TaskStatus.CLAIMED)
    task.claimed_at, task.created_at = None, 0.0
    orch = _orch_with_live_agent(runtime_s=1, timeout_s=1_800)
    orch._agents["A-1"].status = "dead"
    with patch("bernstein.core.orchestration.orchestrator.fail_task") as fail:
        assert Orchestrator._release_stale_claims(orch, [task]) == 1
    orch._retry_or_fail_task.assert_called_once()
    fail.assert_not_called()


def test_a_running_task_is_released_only_when_its_own_agent_is_known_dead() -> None:
    orch = _orch_with_live_agent(runtime_s=1, timeout_s=1_800)
    assert not Orchestrator._holder_died(orch, "T-live")

    orch._agents["A-1"].status = "dead"
    assert Orchestrator._holder_died(orch, "T-live")
    assert not Orchestrator._holder_died(orch, "T-of-a-remote-worker")


def test_live_agent_long_past_its_budget_loses_its_claim(make_task: Any) -> None:
    """The reaper should have extended or killed it by now, so the claim is given up."""
    task = make_task(id="T-live", title="t", description="d", status=TaskStatus.CLAIMED)
    task.claimed_at = time.time() - 2705
    orch = _orch_with_live_agent(runtime_s=2705, timeout_s=1800)

    with patch("bernstein.core.orchestration.orchestrator.fail_task") as fail:
        released = Orchestrator._release_stale_claims(orch, [task])

    assert released == 1
    fail.assert_called_once()
    assert fail.call_args.args[2] == "T-live"
    # The agent is alive here, so the record must not say that there was none.
    assert "no live agent" not in fail.call_args.kwargs["reason"]
    assert "A-1" in fail.call_args.kwargs["reason"]
