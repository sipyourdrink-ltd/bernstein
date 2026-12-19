"""Detached task server exits when its orchestrator stays gone."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from bernstein.core.server.orphan_watchdog import (
    ENV_FLAG,
    orphan_watchdog_loop,
    owner_alive,
    watchdog_enabled,
)


def test_owner_alive_false_for_missing_or_garbage_pid_file(tmp_path: Path) -> None:
    assert owner_alive(tmp_path / "spawner.pid") is False
    (tmp_path / "spawner.pid").write_text("not-a-pid")
    assert owner_alive(tmp_path / "spawner.pid") is False


def test_owner_alive_true_for_live_pid(tmp_path: Path) -> None:
    pid_file = tmp_path / "spawner.pid"
    pid_file.write_text(str(os.getpid()))
    assert owner_alive(pid_file) is True


def test_watchdog_enabled_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_FLAG, raising=False)
    assert watchdog_enabled() is False
    monkeypatch.setenv(ENV_FLAG, "1")
    assert watchdog_enabled() is True


def test_loop_fires_after_consecutive_misses(tmp_path: Path) -> None:
    fired: list[int] = []
    asyncio.run(
        orphan_watchdog_loop(
            tmp_path / "spawner.pid",
            startup_grace_s=0,
            interval_s=0,
            misses_before_exit=3,
            on_orphaned=lambda: fired.append(1),
        )
    )
    assert fired == [1]


def test_loop_resets_misses_when_owner_returns(tmp_path: Path) -> None:
    pid_file = tmp_path / "spawner.pid"
    # dead, dead, alive (reset), dead, dead, dead -> fires on the 6th check.
    answers = iter([False, False, True, False, False, False])
    calls: list[int] = []

    def _alive(_path: Path) -> bool:
        calls.append(1)
        return next(answers)

    with patch("bernstein.core.server.orphan_watchdog.owner_alive", _alive):
        asyncio.run(
            orphan_watchdog_loop(
                pid_file,
                startup_grace_s=0,
                interval_s=0,
                misses_before_exit=3,
                on_orphaned=lambda: None,
            )
        )
    assert len(calls) == 6
