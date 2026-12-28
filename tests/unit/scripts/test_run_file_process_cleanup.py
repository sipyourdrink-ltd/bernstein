"""A per-file pytest process must not leave live descendants behind (#8246)."""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from scripts import run_tests

# Disconnect the sleeper from pytest's output pipes: EOF must not depend on
# its exit. Bound its lifetime even if the outer test is interrupted, but let
# it outlive every limit below: a runner that waits for it must not pass.
_SPAWNER = """
import json
import subprocess
import sys
import time
from pathlib import Path

import psutil


def test_spawn():
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    processes = [psutil.Process(), psutil.Process(child.pid)]
    record = Path(__file__).with_suffix(".json")
    partial = record.with_suffix(".tmp")
    partial.write_text(json.dumps([(p.pid, p.create_time()) for p in processes]), encoding="utf-8")
    partial.replace(record)
    time.sleep({delay})
"""

#: How long a loaded host may take to start pytest and the sleeper.
_STARTUP_LIMIT_S = 60

#: The file limit in the timeout case.
_FILE_LIMIT_S = 3


def _clock_expiring_once_recorded(record: Path) -> SimpleNamespace:
    """Stand in for ``run_tests.time`` so the deadline cannot beat the child's start.

    The clock stands still until the child is recorded, then shows one second
    more than ``_FILE_LIMIT_S``: a runner that waits for a longer limit does not
    time out. Without a record it jumps past any deadline after
    ``_STARTUP_LIMIT_S``, so a child that never starts fails the test instead of
    hanging it.
    """
    give_up = time.monotonic() + _STARTUP_LIMIT_S

    def monotonic() -> float:
        if record.exists():
            return _FILE_LIMIT_S + 1.0
        return math.inf if time.monotonic() >= give_up else 0.0

    return SimpleNamespace(monotonic=monotonic, sleep=time.sleep)


def _live_processes(record: Path) -> list[psutil.Process]:
    live: list[psutil.Process] = []
    for pid, created in json.loads(record.read_text(encoding="utf-8")):
        try:
            proc = psutil.Process(pid)
            if proc.create_time() == created and proc.status() != psutil.STATUS_ZOMBIE:
                live.append(proc)
        except psutil.NoSuchProcess:
            pass
    return live


@pytest.mark.parametrize("timeout", [False, True], ids=["exit", "timeout"])
def test_run_file_cleans_up_descendants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout: bool) -> None:
    path = tmp_path / "test_spawn.py"
    record = path.with_suffix(".json")
    path.write_text(_SPAWNER.format(delay=30 if timeout else 0), encoding="utf-8")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    # Windows waits on the process handle, so there the file limit is wall time.
    monkeypatch.setenv(run_tests.TEST_FILE_TIMEOUT_ENV, str(_FILE_LIMIT_S if timeout else _STARTUP_LIMIT_S))
    if timeout:
        monkeypatch.setattr(run_tests, "time", _clock_expiring_once_recorded(record))
    # -c makes /dev the confcutdir. Unless it is overridden, pytest then lists
    # every parent of the test file, the system temp directory included.
    args = ["-c", os.devnull, "--noconftest", "--confcutdir", str(tmp_path)]
    try:
        if timeout:
            with pytest.raises(subprocess.TimeoutExpired):
                run_tests.run_file(path, args)
        else:
            _, code, _, output, _ = run_tests.run_file(path, args)
            assert code == 0, output
        assert record.exists(), "pytest never started the child"
        assert not _live_processes(record), "process survived run_file"
    finally:
        if record.exists():
            for proc in _live_processes(record):
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except psutil.NoSuchProcess:
                    pass
