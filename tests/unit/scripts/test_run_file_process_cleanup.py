"""A per-file pytest process must not leave live descendants behind (#8246)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import psutil
import pytest
from scripts import run_tests

# Disconnect the sleeper from pytest's output pipes: EOF must not depend on
# its exit. Bound its lifetime even if the outer test is interrupted.
_SPAWNER = """
import json
import subprocess
import sys
import time
from pathlib import Path

import psutil


def test_spawn():
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    processes = [psutil.Process(), psutil.Process(child.pid)]
    Path(__file__).with_suffix(".json").write_text(
        json.dumps([(p.pid, p.create_time()) for p in processes]), encoding="utf-8"
    )
    time.sleep({delay})
"""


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
    monkeypatch.setenv(run_tests.TEST_FILE_TIMEOUT_ENV, "3" if timeout else "15")
    args = ["-c", os.devnull, "--noconftest"]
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
