#!/usr/bin/env python3
"""Run each test file in a separate subprocess to prevent memory leaks.

pytest keeps references to test objects for the entire session. With 2000+
tests this can grow to 100+ GB. Running each file in its own process caps
memory at whatever a single file needs (~200MB max).

Usage:
    python scripts/run_tests.py              # run all unit tests (parallel by default)
    python scripts/run_tests.py -x           # stop on first failure
    python scripts/run_tests.py -k adapter   # filter by keyword
    python scripts/run_tests.py tests/unit/test_router.py    # run one file
    python scripts/run_tests.py tests/unit/test_router.py::test_pick  # one test
    python scripts/run_tests.py tests/integration          # run one directory
    python scripts/run_tests.py --parallel 4 # run 4 files at once
    python scripts/run_tests.py --parallel 1 # force sequential execution
    python scripts/run_tests.py --coverage   # collect coverage and emit coverage.json
    python scripts/run_tests.py --shard 1/4  # run only shard 1 of 4 (CI fan-out)
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import re
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping
    from multiprocessing.sharedctypes import Synchronized
    from typing import Any, Literal

# Changed paths for which an empty affected set is a coverage hole rather than
# a legitimate no-op, so the shards fail closed instead of reporting green.
_TEST_REQUIRED_PREFIXES = (
    ".github/workflows/",
    "scripts/",
    "src/",
    "tests/",
)

# Test suites that are exempt from the fail-closed rule above.
#
# The affected-test selector's dependency map indexes only the suites listed in
# ``scripts/test_impact.TEST_DIRS`` (tests/unit and tests/integration). A change
# confined to any other suite therefore yields an empty affected set no matter
# what the change contains, so the fail-closed rule would reject it forever.
#
# The suites listed here are safe to exempt because each one is executed in
# full, unconditionally, by its own required job on every pull request, so the
# shards are not the surface that covers them. Only add a prefix here once that
# is true of it; ``tests/unit/scripts/test_run_tests_affected_gate.py`` pins
# both halves of that condition.
_SELF_COVERED_TEST_PREFIXES = (
    "tests/contract/",
    "tests/property/",
    "tests/snapshot/",
)

DEFAULT_TEST_FILE_TIMEOUT_SECONDS = 300
TEST_FILE_TIMEOUT_ENV = "BERNSTEIN_TEST_FILE_TIMEOUT_SECONDS"

# Directory discovered when no ``--test-dir`` is passed. The CI shards rely on
# this default, and scripts/check_test_collection.py reads this constant to
# derive what the shards collect, so the two cannot drift apart.
DEFAULT_TEST_DIR = "tests/unit"

# Committed per-file timings used by ``shard_files`` to duration-balance CI
# shards (issue #4840). Missing keys fall back to ``DEFAULT_SHARD_DURATION_S``.
DEFAULT_SHARD_DURATIONS_REL = "tests/fixtures/ci/test-shard-durations.json"
DEFAULT_SHARD_DURATION_S = 1.0
SHARD_DURATIONS_SCHEMA_VERSION = 1

# A heavily-parallel shard can transiently exhaust the OS thread table, which
# surfaces as this CPython error rather than a genuine test failure. A single
# serial retry distinguishes the environmental flake from a real regression.
_THREAD_EXHAUSTION_MARKER = "RuntimeError: can't start new thread"

# Per-file outcomes. "Ran nothing" is a state of its own, not a flavour of
# passing: a file whose tests all skipped, or that pytest collected nothing
# from, executed no assertion and cannot be counted as evidence that the
# suite ran. It stays non-fatal (a credential-gated integration file and an
# empty impact-based selection are both legitimate), but it is reported and
# totalled separately so "N files passed" means what a reviewer reads it as.
OUTCOME_PASSED = "passed"
OUTCOME_NO_TESTS = "no-tests"
OUTCOME_FAILED = "failed"
# A file whose process died before pytest printed anything to report on: a
# segfault, an OOM kill, a hard exit from inside a test. It counts towards the
# same failure total, but there is no failure section to quote, so it is
# reported by its exit status instead of by whatever the file printed last.
OUTCOME_CRASHED = "crashed"

# pytest's terminal summary counts, e.g. "1 failed, 2 passed in 0.30s".
_PYTEST_COUNT_RE = re.compile(
    r"\b(?P<count>\d+)\s+(?P<outcome>passed|failed|error|errors|skipped|xfailed|xpassed|deselected)\b"
)
# The tail every completed pytest run prints, e.g. "in 0.30s" / "in 1.20 s".
_PYTEST_DURATION_RE = re.compile(r"\bin\s+[\d.]+\s*s\b")
_PYTEST_NO_TESTS_RE = re.compile(r"\bno tests ran\b", re.IGNORECASE)

# Outcomes that mean a test body actually executed. ``skipped`` and
# ``deselected`` are deliberately absent: neither ran anything.
_EXECUTED_OUTCOMES = frozenset({"passed", "failed", "error", "errors", "xfailed", "xpassed"})

#: Files that are memory-heavy (e.g., create hermetic venvs) and must not be
#: co-scheduled with other workers. Run sequentially to avoid CI OOM.
MEMORY_HEAVY_FILES: frozenset[str] = frozenset(
    {
        "test_standalone_receipt_verifier.py",
        "test_volunteer_sandbox_egress.py",
    }
)

# pytest builds every ``tmp_path`` under ``$PYTEST_DEBUG_TEMPROOT`` and keeps a
# ``pytest-current`` symlink in the ``pytest-of-<user>`` directory it creates
# there. Workers that inherit one root rewrite that symlink concurrently and
# the loser fails on whichever test was building a ``tmp_path`` at the time
# (issue #5777), so each worker is handed a root of its own instead.
PYTEST_TEMPROOT_ENV = "PYTEST_DEBUG_TEMPROOT"

#: Prefix of the run-unique parent directory holding one root per worker.
TEMP_ROOT_PREFIX = "bernstein-tests-"

#: This pool worker's own temporary root, claimed once by
#: ``_bind_worker_temp_root`` and read by every ``run_file`` call it serves.
_WORKER_TEMP_ROOT: Path | None = None


def create_run_temp_parent() -> Path:
    """Create the run-unique parent directory that holds every worker root."""
    return Path(tempfile.mkdtemp(prefix=TEMP_ROOT_PREFIX))


def worker_temp_root(parent: Path, index: int) -> Path:
    """Create and return worker *index*'s own pytest temporary root."""
    root = parent / f"w{index}"
    root.mkdir(parents=True, exist_ok=True)
    return root


def remove_run_temp_parent(parent: Path | None) -> None:
    """Remove the run parent, and with it every worker root beneath it."""
    if parent is None:
        return
    shutil.rmtree(parent, ignore_errors=True)


def worker_env(temp_root: Path | None) -> dict[str, str]:
    """Return the child environment for a worker owning *temp_root*.

    A copy, never the live mapping: the parent process keeps whatever
    ``PYTEST_DEBUG_TEMPROOT`` it was started with.
    """
    env = dict(os.environ)
    if temp_root is not None:
        env[PYTEST_TEMPROOT_ENV] = str(temp_root)
    return env


def _bind_worker_temp_root(parent: str, counter: Synchronized[int]) -> None:
    """Pool initializer: claim the next worker index under *parent*.

    ``counter`` is shared across the pool so the index is unique per worker
    rather than per submitted file: a worker outlives the file it was started
    for, so a per-file index would let two live workers share a root.
    """
    global _WORKER_TEMP_ROOT
    with counter.get_lock():
        index = counter.value
        counter.value = index + 1
    _WORKER_TEMP_ROOT = worker_temp_root(Path(parent), index)


def split_memory_heavy(files: list[Path]) -> tuple[list[Path], list[Path]]:
    """Split files into normal and memory-heavy lists for scheduling."""
    heavy = [f for f in files if f.name in MEMORY_HEAVY_FILES]
    normal = [f for f in files if f.name not in MEMORY_HEAVY_FILES]
    return normal, heavy


def summarize_pytest_counts(output: str) -> dict[str, int] | None:
    """Return pytest's terminal-summary counts, or ``None`` if there is none.

    ``None`` is the load-bearing case: pytest prints a terminal summary on
    every completed run, so its absence means the subprocess did not finish
    as pytest. A test that reaches ``os.execv`` replaces the pytest process
    with another program, which exits 0 having run nothing - the shape that
    used to be indistinguishable from a pass.
    """
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if _PYTEST_NO_TESTS_RE.search(stripped):
            return {}
        if not _PYTEST_DURATION_RE.search(stripped):
            continue
        counts = {m.group("outcome"): int(m.group("count")) for m in _PYTEST_COUNT_RE.finditer(stripped)}
        if counts:
            return counts
    return None


def executed_test_count(counts: dict[str, int]) -> int:
    """Number of tests whose body actually ran, per pytest's own counts."""
    return sum(value for outcome, value in counts.items() if outcome in _EXECUTED_OUTCOMES)


def classify_file_outcome(code: int, output: str) -> str:
    """Classify one test file's subprocess result.

    - ``OUTCOME_CRASHED``: the process was killed by a signal, or exited
      non-zero without a pytest summary.
    - ``OUTCOME_FAILED``: pytest reported a failure, *or* exited 0 without a
      terminal summary (the process was replaced mid-run).
    - ``OUTCOME_NO_TESTS``: pytest ran to completion and executed nothing
      (exit code 5, or every test skipped).
    - ``OUTCOME_PASSED``: pytest ran at least one test and none failed.
    """
    if code < 0:
        # Nested subprocesses can print pytest summaries before this process dies.
        return OUTCOME_CRASHED
    if code == 5:
        return OUTCOME_NO_TESTS
    if code != 0:
        if summarize_pytest_counts(output) is None:
            return OUTCOME_CRASHED
        return OUTCOME_FAILED
    counts = summarize_pytest_counts(output)
    if counts is None:
        return OUTCOME_FAILED
    if executed_test_count(counts) == 0:
        return OUTCOME_NO_TESTS
    return OUTCOME_PASSED


def test_file_timeout_seconds() -> int:
    """Return the per-file subprocess timeout in seconds."""
    raw = os.environ.get(TEST_FILE_TIMEOUT_ENV)
    if raw is None or raw == "":
        return DEFAULT_TEST_FILE_TIMEOUT_SECONDS
    try:
        timeout = int(raw)
    except ValueError as exc:
        raise ValueError(f"{TEST_FILE_TIMEOUT_ENV} must be an integer number of seconds") from exc
    if timeout < 1:
        raise ValueError(f"{TEST_FILE_TIMEOUT_ENV} must be at least 1 second")
    return timeout


def _default_workers() -> int:
    """Pick a sensible default worker count: min(cpu_count, 8), at least 1."""
    cpus = os.cpu_count() or 1
    return min(cpus, 8)


def discover_test_files(test_dir: Path, keyword: str | None = None) -> list[Path]:
    """Find all test_*.py files recursively, optionally filtered by keyword."""
    files = sorted(test_dir.rglob("test_*.py"))
    if keyword:
        files = [f for f in files if keyword in f.stem]
    return files


def split_test_targets(entries: list[str]) -> tuple[list[Path], list[str], list[str]]:
    """Split positional CLI entries into explicit test targets and pytest args.

    Positional entries serve two purposes that must not be conflated. An entry
    naming an existing test file, directory, or ``file::node-id`` selects what
    to run; anything else - flags and their values, such as the
    ``no:cacheprovider`` in ``-p no:cacheprovider`` - is passed through to
    every pytest subprocess unchanged.

    Returns ``(targets, passthrough, missing)``. ``missing`` holds entries that
    look like a path but do not exist: a mistyped path is a typo, not a pytest
    argument, and silently forwarding it would turn an intended targeted run
    into a full-suite run.
    """
    targets: list[Path] = []
    passthrough: list[str] = []
    missing: list[str] = []
    for entry in entries:
        if entry.startswith("-"):
            passthrough.append(entry)
            continue
        head = Path(entry.split("::", 1)[0])
        if head.is_dir():
            targets.extend(sorted(head.rglob("test_*.py")))
        elif head.is_file():
            targets.append(Path(entry))
        elif head.suffix == ".py" or "/" in entry or os.sep in entry:
            missing.append(entry)
        else:
            passthrough.append(entry)
    return targets, passthrough, missing


def dedupe_paths(paths: list[Path]) -> list[Path]:
    """Drop duplicate paths, preserving first-seen order."""
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def parse_shard_spec(spec: str) -> tuple[int, int]:
    """Parse a ``i/N`` shard spec into ``(shard_index, shard_count)``.

    ``shard_index`` is 1-based and must satisfy ``1 <= i <= N``; ``N`` must be
    a positive integer. Raises ``ValueError`` on any malformed or out-of-range
    input so the CLI fails loudly rather than silently running the wrong slice.
    """
    parts = spec.split("/")
    if len(parts) != 2:
        raise ValueError(f"shard spec must be 'i/N' (got {spec!r})")
    try:
        shard_index = int(parts[0])
        shard_count = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"shard spec parts must be integers (got {spec!r})") from exc
    if shard_count < 1:
        raise ValueError(f"shard count must be >= 1 (got {shard_count})")
    if not 1 <= shard_index <= shard_count:
        raise ValueError(f"shard index {shard_index} out of range 1..{shard_count}")
    return shard_index, shard_count


def default_shard_durations_path() -> Path:
    """Return the committed durations file path (repo-root relative layout)."""
    return Path(__file__).resolve().parent.parent / DEFAULT_SHARD_DURATIONS_REL


def durations_key(path: Path, root: Path | None = None) -> str:
    """Normalize *path* to a repo-root-relative POSIX key for the durations map."""
    base = root if root is not None else Path(__file__).resolve().parent.parent
    resolved = path if path.is_absolute() else (Path.cwd() / path)
    try:
        return resolved.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix().replace("\\", "/")


def load_shard_durations(path: Path | None = None) -> dict[str, float]:
    """Load ``{relative_posix_path: seconds}`` from the committed durations file.

    Returns an empty dict when the file is absent or unreadable so callers can
    fall back to the count-balanced modulo partition.
    """
    target = path if path is not None else default_shard_durations_path()
    try:
        raw: object = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    doc = cast("dict[str, object]", raw)
    durations_raw = doc.get("durations_s", doc)
    if not isinstance(durations_raw, dict):
        return {}
    out: dict[str, float] = {}
    for key_obj, value_obj in cast("dict[str, object]", durations_raw).items():
        if not isinstance(key_obj, str):
            continue
        if isinstance(value_obj, bool) or not isinstance(value_obj, int | float):
            continue
        if float(value_obj) < 0:
            continue
        out[key_obj.replace("\\", "/")] = float(value_obj)
    return out


def write_shard_durations(path: Path, durations: Mapping[str, float], *, merge: bool = True) -> None:
    """Write a deterministic durations document; optionally merge with *path*."""
    merged: dict[str, float] = load_shard_durations(path) if merge and path.exists() else {}
    for key, value in durations.items():
        if value < 0:
            continue
        merged[key.replace("\\", "/")] = float(value)
    doc = {
        "schema_version": SHARD_DURATIONS_SCHEMA_VERSION,
        "durations_s": {key: merged[key] for key in sorted(merged)},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def partition_files_by_duration(
    files: list[Path],
    shard_count: int,
    durations: Mapping[str, float],
    *,
    default_duration_s: float = DEFAULT_SHARD_DURATION_S,
    root: Path | None = None,
) -> list[list[Path]]:
    """Greedy LPT partition of *files* into ``shard_count`` duration-balanced shards.

    Files are ordered by ``(-duration, durations_key)`` so ties are path-stable.
    Each file lands in the currently lightest shard (lowest index on a tie).
    Within each shard, files are restored to their original *files* order so
    execution order stays a subsequence of discovery order.
    """
    bucket_files: list[list[Path]] = [[] for _ in range(shard_count)]
    bucket_durations = [0.0] * shard_count
    timed = [(path, float(durations.get(durations_key(path, root), default_duration_s))) for path in files]
    timed.sort(key=lambda item: (-item[1], durations_key(item[0], root)))
    for path, duration in timed:
        lightest = min(range(shard_count), key=lambda index: bucket_durations[index])
        bucket_files[lightest].append(path)
        bucket_durations[lightest] += duration

    index_of = {path: index for index, path in enumerate(files)}
    for bucket in bucket_files:
        bucket.sort(key=lambda path: index_of[path])
    return bucket_files


def shard_files(
    files: list[Path],
    shard_index: int,
    shard_count: int,
    durations: Mapping[str, float] | None = None,
) -> list[Path]:
    """Return the deterministic 1-based ``shard_index`` of ``shard_count`` shards.

    When *durations* is non-empty, partition with greedy longest-processing-time
    first over those timings (unknown files use ``DEFAULT_SHARD_DURATION_S``).
    Otherwise fall back to position modulo over the (already sorted) ``files``
    list: shard ``i`` owns every file whose index ``j`` satisfies
    ``j % shard_count == i - 1``.

    Both paths are:

    - **deterministic + stable** - no hashing, no salt; the same inputs always
      yield the same slice across runs and machines (the repo's determinism
      contract);
    - **complete + disjoint** - every file lands in exactly one shard;
    - **order-preserving** - each shard is a subsequence of ``files``.

    The modulo path is also count-balanced (sizes differ by at most one). The
    durations path is duration-balanced instead: that is what collapses the
    multi-minute wall spread between CI shards (issue #4840).
    """
    if shard_count < 1:
        raise ValueError(f"shard count must be >= 1 (got {shard_count})")
    if not 1 <= shard_index <= shard_count:
        raise ValueError(f"shard index {shard_index} out of range 1..{shard_count}")
    if durations:
        return partition_files_by_duration(files, shard_count, durations)[shard_index - 1]
    return [f for j, f in enumerate(files) if j % shard_count == shard_index - 1]


def _run_isolated(cmd: list[str], *, timeout: int, env: dict[str, str]) -> sp.CompletedProcess[str]:
    """Capture a test file without waiting for inherited pipes to reach EOF."""
    import psutil

    from bernstein.core.config.platform_compat import (
        WindowsJobObject,
        process_group_popen_kwargs,
        reap_owned_process_tree,
    )

    options = process_group_popen_kwargs()
    if sys.platform == "win32":
        # CREATE_SUSPENDED: a job covers only descendants born after assignment.
        options["creationflags"] |= 0x00000004
    with (
        tempfile.TemporaryFile(mode="w+t") as stdout,
        tempfile.TemporaryFile(mode="w+t") as stderr,
        WindowsJobObject() as job,
        sp.Popen(cmd, stdout=stdout, stderr=stderr, env=env, **options) as proc,
    ):
        try:
            if sys.platform == "win32":
                if not job.create() or not job.assign(proc.pid):
                    proc.kill()
                    raise RuntimeError("Could not supervise pytest with a Windows Job Object")
                psutil.Process(proc.pid).resume()
                proc.wait(timeout=timeout)
            else:
                # Keep the exited leader unreaped: its PID pins our process
                # group until the first signal, even if pytest has crashed.
                leader = psutil.Process(proc.pid)
                deadline = time.monotonic() + timeout
                while leader.status() != psutil.STATUS_ZOMBIE:
                    if time.monotonic() >= deadline:
                        raise sp.TimeoutExpired(cmd, timeout)
                    time.sleep(0.01)
        finally:
            receipt = reap_owned_process_tree(proc, job=job, grace_seconds=0.2, poll_interval=0.01)
            if not receipt.confirmed_dead:
                print(f"WARNING: could not confirm pytest group {proc.pid} exited", file=sys.stderr)
        stdout.seek(0)
        stderr.seek(0)
        return sp.CompletedProcess(cmd, proc.wait(), stdout.read(), stderr.read())


class _Commands:
    """One local entry point for captured text commands, with optional tree supervision."""

    @staticmethod
    def run(
        cmd: list[str], *, isolated: bool = False, text: Literal[True] = True, **kwargs: Any
    ) -> sp.CompletedProcess[str]:
        if isolated:
            return _run_isolated(cmd, **kwargs)
        return sp.run(cmd, text=text, **kwargs)


subprocess = _Commands()


def run_file(
    path: Path,
    extra_args: list[str],
    coverage: bool = False,
    temp_root: Path | None = None,
) -> tuple[Path, int, float, str, str]:
    """Run a single test file in a subprocess.

    Returns ``(path, exitcode, duration, output, stderr)``. ``output`` is stdout
    and stderr combined, as every caller reads it; ``stderr`` is also returned on
    its own because the suite runs uncaptured, so when the process dies without a
    pytest summary its stderr is the only part of the output that is about the
    death rather than about some test that printed as it went.

    When ``coverage`` is True, the process is wrapped in ``coverage run`` with a
    parallel-safe data file so that many subprocesses can be combined later.

    ``temp_root`` overrides the pytest temporary root for this subprocess; it
    defaults to the root bound to the calling pool worker, or to whatever the
    parent inherited when there is none.
    """
    if coverage:
        cmd = [
            sys.executable,
            "-m",
            "coverage",
            "run",
            "--parallel-mode",
            "-m",
            "pytest",
            str(path),
            "-x",
            "-q",
            "--tb=short",
            "-p",
            "no:cacheprovider",
            "-s",
            *extra_args,
        ]
    else:
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            str(path),
            "-x",
            "-q",
            "--tb=short",
            "-p",
            "no:cacheprovider",
            "-s",
            *extra_args,
        ]
    start = time.monotonic()
    result = subprocess.run(
        cmd,
        isolated=True,
        timeout=test_file_timeout_seconds(),
        env=worker_env(temp_root if temp_root is not None else _WORKER_TEMP_ROOT),
    )
    duration = time.monotonic() - start
    output = result.stdout + result.stderr
    return path, result.returncode, duration, output, result.stderr


def retry_on_thread_exhaustion(
    path: Path,
    extra_args: list[str],
    code: int,
    output: str,
    coverage: bool = False,
) -> tuple[int, float, str, str] | None:
    """Re-run *path* once serially when it failed from OS thread exhaustion.

    Returns the retry ``(code, duration, output, stderr)`` when the original failure
    carried the thread-exhaustion marker, otherwise ``None`` (no retry). The
    retry runs the same isolated subprocess as ``run_file``; because the caller
    invokes it serially, the transient thread pressure has cleared by then.
    """
    if code == 0 or _THREAD_EXHAUSTION_MARKER not in output:
        return None
    _path, retry_code, retry_duration, retry_output, retry_stderr = run_file(path, extra_args, coverage=coverage)
    return retry_code, retry_duration, retry_output, retry_stderr


def _format_exit_status(code: int) -> str:
    """Describe a subprocess exit status, naming the signal when one killed it."""
    if code >= 0:
        return f"exit code {code}"
    try:
        return f"killed by signal {-code} ({signal.Signals(-code).name})"
    except ValueError:
        return f"killed by signal {-code}"


def _print_process_output(output: str, stderr: str) -> None:
    """Retain both captured streams when pytest supplied no failure sections."""
    # run_file concatenates stdout and stderr; remove only that exact suffix.
    stdout = output.removesuffix(stderr) if stderr else output
    for name, stream in (("stdout", stdout), ("stderr", stderr)):
        print(f"       {name}:")
        if not stream:
            print(f"       it wrote nothing to {name}")
        for line in stream.splitlines():
            print(f"       {line}")


def _print_failure_summary(output: str, stderr: str = "", exit_status: str = "") -> None:
    """Print the pytest failure summary from subprocess output.

    Extracts the 'FAILURES' section and 'short test summary' rather than
    dumping everything (which can be 1000+ lines with -s / no-capture).

    For a nonzero exit, retain both streams if neither section exists: the
    tail alone can discard the actual failure behind unrelated debug output.
    """
    lines = output.strip().split("\n")
    extracted = _extract_failure_sections(lines)
    if not extracted:
        if exit_status:
            _print_process_output(output, stderr)
            return
        for line in lines[-30:]:
            if line.strip():
                print(f"       {line}")
        return
    for line in extracted:
        print(f"       {line}")


def _extract_failure_sections(lines: list[str]) -> list[str]:
    """Extract FAILURES and short test summary sections from output lines."""
    result: list[str] = []
    in_section = False
    for line in lines:
        stripped = line.strip()
        if ("FAILURES" in stripped and "===" in stripped) or "short test summary" in stripped:
            in_section = True
        if in_section:
            result.append(line)
            if len(result) > 80:
                result.append("... (truncated)")
                break
    return result


def _format_counts(counts: dict[str, int]) -> str:
    """Render pytest's per-outcome counts for one line of the run log."""
    if not counts:
        return "nothing collected"
    return ", ".join(f"{value} {outcome}" for outcome, value in sorted(counts.items()))


def _report_file_result(label: str, code: int, duration: float, output: str, stderr: str = "") -> str:
    """Report a single file result. Returns the ``OUTCOME_*`` classification."""
    outcome = classify_file_outcome(code, output)
    if outcome in (OUTCOME_PASSED, OUTCOME_NO_TESTS):
        # Report pytest's own counts rather than whatever the subprocess
        # happened to print last: with -s a test's stdout is not captured, so
        # the last line is often unrelated to the result being reported.
        counts = summarize_pytest_counts(output) or {}
        detail = _format_counts(counts)
        prefix = "PASS" if outcome == OUTCOME_PASSED else "NO TESTS"
        print(f"  {prefix} {label} ({duration:.1f}s) {detail}")
        return outcome
    if outcome == OUTCOME_CRASHED:
        # The native exit status remains authoritative even if a nested pytest
        # subprocess printed a summary before this process was killed.
        exit_status = _format_exit_status(code)
        print(f"  CRASH {label} ({duration:.1f}s) {exit_status}")
        _print_failure_summary(output, stderr=stderr, exit_status=exit_status)
        return outcome
    if code == 0:
        # Exit 0 with no pytest terminal summary: the subprocess stopped being
        # pytest before it could report. Nothing was verified.
        print(f"  FAIL {label} ({duration:.1f}s) exited 0 without a pytest summary; the process was replaced mid-run")
        _print_failure_summary(output)
        return outcome
    exit_status = _format_exit_status(code)
    print(f"  FAIL {label} ({duration:.1f}s) {exit_status}")
    _print_failure_summary(output, stderr=stderr, exit_status=exit_status)
    return outcome


def _print_totals(passed: int, failed: int, no_tests: Collection[Path], total: int) -> None:
    """Print the per-file totals with ran-nothing broken out, naming each file.

    The per-file lines are printed only for failures, so on a green shard the
    totals are the whole record. "1 ran no tests" out of several hundred names
    nothing: a reader cannot tell which file executed nothing, and cannot check
    whether the file they care about was among the ones that ran at all. The
    names are cheap -- this bucket is a handful of files on a normal shard --
    and they are what makes the count auditable.
    """
    print(f"Files: {passed} passed, {failed} failed, {len(no_tests)} ran no tests, {total} total")
    for path in sorted(no_tests):
        print(f"  ran no tests: {path}")


def run_sequential(
    files: list[Path],
    extra_args: list[str],
    fail_fast: bool,
    coverage: bool = False,
    recorded_durations: dict[str, float] | None = None,
) -> int:
    """Run test files one by one."""
    passed = 0
    failed = 0
    no_tests: list[Path] = []
    total_duration = 0.0

    for i, path in enumerate(files, 1):
        label = f"[{i}/{len(files)}] {durations_key(path)}"
        try:
            _fpath, code, duration, output, stderr = run_file(path, extra_args, coverage=coverage)
        except sp.TimeoutExpired as exc:
            print(f"  TIMEOUT {label} (>{exc.timeout:g}s)")
            failed += 1
            if fail_fast:
                break
            continue

        retry = retry_on_thread_exhaustion(path, extra_args, code, output, coverage=coverage)
        if retry is not None:
            print(f"  RETRIED (thread exhaustion) {label}")
            code, duration, output, stderr = retry

        total_duration += duration
        if recorded_durations is not None:
            recorded_durations[durations_key(path)] = duration
        outcome = _report_file_result(label, code, duration, output, stderr)
        if outcome == OUTCOME_PASSED:
            passed += 1
        elif outcome == OUTCOME_NO_TESTS:
            no_tests.append(path)
        else:
            failed += 1
            if fail_fast:
                break

    print(f"\n{'=' * 60}")
    _print_totals(passed, failed, no_tests, len(files))
    print(f"Time:  {total_duration:.1f}s")
    return 1 if failed else 0


def run_parallel(
    files: list[Path],
    extra_args: list[str],
    workers: int,
    fail_fast: bool,
    coverage: bool = False,
    recorded_durations: dict[str, float] | None = None,
) -> int:
    """Run test files in parallel using concurrent.futures."""
    from concurrent.futures import ProcessPoolExecutor, as_completed

    passed = 0
    failed = 0
    no_tests: list[Path] = []
    done = 0
    total = len(files)
    abort = False
    wall_start = time.monotonic()

    print(f"  Workers: {workers}")

    # One temporary root per worker, all under a single run-unique parent so
    # the whole run is torn down by one rmtree below (issue #5777).
    temp_parent = create_run_temp_parent()
    try:
        normal_files, heavy_files = split_memory_heavy(files)
        total = len(files)

        # Run normal files in parallel
        counter = multiprocessing.Value("i", 0)
        with ProcessPoolExecutor(
            max_workers=workers,
            initializer=_bind_worker_temp_root,
            initargs=(str(temp_parent), counter),
        ) as pool:
            futures = {pool.submit(run_file, f, extra_args, coverage): f for f in normal_files}
            for future in as_completed(futures):
                if abort:
                    future.cancel()
                    continue
                try:
                    fpath, code, duration, output, stderr = future.result(timeout=360)
                except Exception as exc:
                    fpath = futures[future]
                    done += 1
                    print(f"  ERROR [{done}/{total}] {durations_key(fpath)}: {exc}")
                    failed += 1
                    if fail_fast:
                        abort = True
                        for f in futures:
                            f.cancel()
                    continue

                retry = retry_on_thread_exhaustion(fpath, extra_args, code, output, coverage=coverage)
                if retry is not None:
                    print(f"  RETRIED (thread exhaustion) {durations_key(fpath)}")
                    code, duration, output, stderr = retry

                done += 1
                label = f"[{done}/{total}] {durations_key(fpath)}"
                if recorded_durations is not None:
                    recorded_durations[durations_key(fpath)] = duration
                outcome = _report_file_result(label, code, duration, output, stderr)
                if outcome == OUTCOME_PASSED:
                    passed += 1
                elif outcome == OUTCOME_NO_TESTS:
                    no_tests.append(fpath)
                else:
                    failed += 1
                    if fail_fast:
                        abort = True
                        for f in futures:
                            f.cancel()

        # Run memory-heavy files sequentially to avoid OOM
        if heavy_files:
            print("  Running memory-heavy files sequentially...")
            for f in heavy_files:
                if abort:
                    break
                try:
                    fpath, code, duration, output, stderr = run_file(f, extra_args, coverage)
                except Exception as exc:
                    done += 1
                    print(f"  ERROR [{done}/{total}] {durations_key(f)}: {exc}")
                    failed += 1
                    if fail_fast:
                        abort = True
                    continue

                retry = retry_on_thread_exhaustion(fpath, extra_args, code, output, coverage=coverage)
                if retry is not None:
                    print(f"  RETRIED (thread exhaustion) {durations_key(fpath)}")
                    code, duration, output, stderr = retry

                done += 1
                label = f"[{done}/{total}] {durations_key(f)}"
                if recorded_durations is not None:
                    recorded_durations[durations_key(fpath)] = duration
                outcome = _report_file_result(label, code, duration, output, stderr)
                if outcome == OUTCOME_PASSED:
                    passed += 1
                elif outcome == OUTCOME_NO_TESTS:
                    no_tests.append(fpath)
                else:
                    failed += 1
                    if fail_fast:
                        abort = True

        wall_time = time.monotonic() - wall_start
        print(f"\n{'=' * 60}")
        _print_totals(passed, failed, no_tests, total)
        print(f"Wall:  {wall_time:.1f}s ({workers} workers)")
        return 1 if failed else 0
    finally:
        remove_run_temp_parent(temp_parent)


def _describe_rev(rev: str) -> str:
    """``<rev> (<short sha>)``, or bare ``<rev>`` when git cannot resolve it.

    Best-effort by design: this only ever decorates a message, so a detached
    checkout, a missing ref or no git at all costs the sha and nothing else.
    """
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", rev],
            cwd=Path(__file__).parent.parent,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, sp.CalledProcessError):
        return rev
    return f"{rev} ({sha})" if sha else rev


def _compared_range(base: str) -> str:
    """The comparison an affected-set run actually performed, in words.

    ``--affected HEAD`` compares the WORKING TREE against HEAD, which is not a
    commit range and must not be printed as one.
    """
    if base == "HEAD":
        return f"working tree vs {_describe_rev('HEAD')}"
    return f"{_describe_rev(base)}...{_describe_rev('HEAD')}"


def _report_empty_selection(shard: tuple[int, int] | None, context: str, base: str | None = None) -> None:
    """Print a clear message when the selected file set is empty.

    An empty shard (N greater than the file count, or a small affected set
    split across many shards) is a legitimate no-op that must exit 0 - not a
    discovery failure. The message disambiguates the two for CI log readers.

    ``base`` names the commits that were compared to reach an empty affected
    set, because a run that tested nothing and a run that tested everything
    look identical in the Actions UI: both are a green check (#5111). Without
    the range, "nothing was affected" is unfalsifiable from the outside - the
    reader cannot tell a correct no-op from a diff computed against the wrong
    base. On GitHub Actions the same sentence is also emitted as a ``notice``
    annotation, so it surfaces on the run summary rather than only inside a
    step's log.
    """
    if shard is not None:
        message = f"No {context}test files in shard {shard[0]}/{shard[1]} - nothing to run (empty shard)"
    else:
        suffix = "affected tests found" if context else "test files found"
        message = f"No {suffix} - nothing to run"
    if base is not None:
        message += f"; compared {_compared_range(base)}"
    print(message)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::notice title=Nothing to run::{message}")


def discover_affected_files(base: str) -> list[Path]:
    """Use test_impact.py to find test files affected by changed sources."""
    impact_script = Path(__file__).parent / "test_impact.py"
    if not impact_script.exists():
        print(f"test_impact.py not found at {impact_script}")
        sys.exit(1)

    result = subprocess.run(
        [sys.executable, str(impact_script), "--print-paths", "--base", base],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(result.stderr.strip() or result.stdout.strip() or "test_impact.py failed")
        sys.exit(result.returncode)
    paths = [Path(p.strip()) for p in result.stdout.splitlines() if p.strip()]
    return sorted(paths)


#: Suites the guard-discovery scan walks. A whole-tree guard lives beside the
#: unit tests it is collected with; nothing outside these needs indexing.
_GUARD_SEARCH_DIRS = ("tests/unit", "tests/integration")

#: How a file declares itself a whole-tree guard. Matched as source text rather
#: than by importing the module: discovery runs before pytest starts, and a
#: guard that fails to import must still be selected so the failure is seen.
_GUARD_MARKER = re.compile(r"@pytest\.mark\.whole_tree_guard\b|pytest\.mark\.whole_tree_guard\b")


def discover_whole_tree_guard_files(root: Path | None = None) -> list[Path]:
    """Return every test file carrying the ``whole_tree_guard`` marker.

    A whole-tree guard asserts an invariant by *scanning* the source tree - no
    module under ``core/`` is unreachable, exactly one receipt-verify protocol
    exists - rather than by importing the code it checks. The affected-set
    selector builds its map from import edges, so no diff ever produces one to
    a guard, and a pull request that adds the very thing a guard forbids runs
    green on its own checks and reds in the merge group instead (#5428).

    Args:
        root: Repository root to search under. Defaults to this script's repo.

    Returns:
        Repo-relative paths, sorted, so a run's selection is reproducible.
    """
    base = root if root is not None else Path(__file__).resolve().parent.parent
    found: list[Path] = []
    for search_dir in _GUARD_SEARCH_DIRS:
        directory = base / search_dir
        if not directory.is_dir():
            continue
        for path in directory.rglob("test_*.py"):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:  # pragma: no cover - unreadable file is not a guard
                continue
            if _GUARD_MARKER.search(text):
                found.append(path.relative_to(base))
    return sorted(found)


def discover_changed_files(base: str, diff_filter: str | None = None) -> list[str]:
    """Return repo-relative changed paths for empty affected-set decisions.

    ``diff_filter`` is passed to ``git diff --diff-filter``; ``"D"`` narrows the
    result to the paths the change removes. Untracked files are only collected
    for the unfiltered call, since a file that is not in the index cannot have
    been deleted by the change.
    """
    root = Path(__file__).parent.parent
    filter_args = [f"--diff-filter={diff_filter}"] if diff_filter else []
    try:
        if base == "HEAD":
            unstaged = subprocess.run(
                ["git", "diff", "--name-only", *filter_args, "HEAD"],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            staged = subprocess.run(
                ["git", "diff", "--name-only", *filter_args, "--cached"],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            untracked = (
                []
                if diff_filter
                else subprocess.run(
                    ["git", "ls-files", "--others", "--exclude-standard"],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.splitlines()
            )
            return sorted({path for path in [*unstaged, *staged, *untracked] if path})
        try:
            return subprocess.run(
                ["git", "diff", "--name-only", *filter_args, f"{base}...HEAD"],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
        except sp.CalledProcessError as exc:
            if exc.returncode != 128:
                raise
            return subprocess.run(
                ["git", "diff", "--name-only", *filter_args, f"{base}..HEAD"],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
    except sp.CalledProcessError as exc:
        print(exc.stderr.strip() or f"Unable to inspect changed files against {base}")
        sys.exit(exc.returncode)


def changed_files_require_tests(
    changed_files: list[str],
    deleted_files: Collection[str] = (),
) -> bool:
    """Return True when an empty affected set must fail closed.

    Paths under ``_SELF_COVERED_TEST_PREFIXES`` are ignored: a dedicated
    required job runs those suites in full, and the affected-test selector
    cannot map them, so they can never satisfy the rule. Every other path is
    still judged by ``_TEST_REQUIRED_PREFIXES``, so a mixed change that also
    touches source, scripts, workflows, or an indexed test suite keeps failing
    closed on an empty affected set.

    A test file the change *deletes* is ignored for the same reason. The only
    test the selector could map it to is itself, and it is gone, so no content
    of the change can ever produce a non-empty affected set: a pull request
    that only removes a test file would be permanently unmergeable. Deleted
    paths outside ``tests/`` keep failing closed - a removed module can still
    be covered by tests that imported it.
    """
    deleted_tests = {path for path in (Path(raw).as_posix() for raw in deleted_files) if path.startswith("tests/")}
    return any(
        path.startswith(_TEST_REQUIRED_PREFIXES)
        for path in (Path(raw).as_posix() for raw in changed_files)
        if not path.startswith(_SELF_COVERED_TEST_PREFIXES) and path not in deleted_tests
    )


def main() -> None:
    default_workers = _default_workers()
    parser = argparse.ArgumentParser(description="Run tests in isolated subprocesses")
    parser.add_argument("-x", "--fail-fast", action="store_true", help="Stop on first failure")
    parser.add_argument("-k", "--keyword", help="Filter test files by keyword")
    parser.add_argument(
        "--parallel",
        type=int,
        default=default_workers,
        help=f"Number of parallel workers (1=sequential, default={default_workers})",
    )
    parser.add_argument("--test-dir", default=DEFAULT_TEST_DIR, help="Test directory")
    parser.add_argument(
        "--affected",
        nargs="?",
        const="HEAD",
        metavar="BASE",
        help="Run only tests affected by changes since BASE (default: HEAD = staged+unstaged)",
    )
    parser.add_argument(
        "--coverage",
        action="store_true",
        help="Collect coverage per subprocess and emit coverage.json at the repo root",
    )
    parser.add_argument(
        "--shard",
        metavar="i/N",
        help=(
            "Run only shard i of N (1-based, e.g. '1/4'). The discovered file "
            "list is partitioned deterministically so reruns are reproducible "
            "and the union of all N shards covers every file exactly once. "
            "When "
            f"{DEFAULT_SHARD_DURATIONS_REL} "
            "is present, shards are balanced by recorded duration; otherwise "
            "by file count."
        ),
    )
    parser.add_argument(
        "--durations-file",
        metavar="PATH",
        help=(f"Per-file duration map used to balance --shard partitions (default: {DEFAULT_SHARD_DURATIONS_REL})."),
    )
    parser.add_argument(
        "--record-durations",
        action="store_true",
        help=("Merge measured per-file durations into --durations-file after the run (creates the file if missing)."),
    )
    parser.add_argument(
        "extra",
        nargs="*",
        metavar="TARGET_OR_PYTEST_ARG",
        help=(
            "Test files, directories, or file::node-id targets to run instead of "
            "discovering --test-dir; any other value is passed through to pytest"
        ),
    )
    args = parser.parse_args()

    targets, extra_args, missing = split_test_targets(args.extra)
    if missing:
        for entry in missing:
            print(f"Test path not found: {entry}")
        sys.exit(2)
    if targets and args.affected is not None:
        print("--affected selects test files itself; pass explicit test paths or --affected, not both")
        sys.exit(2)

    workers: int = max(1, args.parallel)

    shard: tuple[int, int] | None = None
    if args.shard is not None:
        try:
            shard = parse_shard_spec(args.shard)
        except ValueError as exc:
            print(f"Invalid --shard {args.shard!r}: {exc}")
            sys.exit(2)

    durations_path = Path(args.durations_file) if args.durations_file else default_shard_durations_path()
    shard_durations = load_shard_durations(durations_path)
    recorded_durations: dict[str, float] | None = {} if args.record_durations else None

    if args.affected is not None:
        affected_files = discover_affected_files(args.affected)
        # The fail-closed decision is a statement about the *affected* set, so
        # it is taken before the guards are unioned in. Guards are selected on
        # every run and would otherwise make the set unconditionally non-empty,
        # which would retire the gate rather than satisfy it.
        if not affected_files:
            changed_files = discover_changed_files(args.affected)
            deleted_files = discover_changed_files(args.affected, diff_filter="D")
            if changed_files_require_tests(changed_files, deleted_files):
                print(
                    "No affected tests found for code or workflow changes; failing closed. "
                    f"Compared {_compared_range(args.affected)}."
                )
                for changed_file in changed_files:
                    print(f"  {changed_file}")
                sys.exit(1)
        # Whole-tree guards scan the tree instead of importing it, so no diff
        # produces an import edge to them and the affected set never contains
        # one. They run on every pull request rather than first failing in the
        # merge group (#5428).
        #
        # The set is fixed and small, so it is carried by the FIRST shard
        # rather than distributed: copying it into every shard would multiply a
        # constant cost by the shard count, and adding it to every shard's
        # slice would mean a shard whose affected set is empty is no longer
        # empty - the contract
        # ``test_empty_affected_shard_remains_success_when_other_shards_have_tests``
        # pins. Unsharded runs take the whole set.
        carries_guards = shard is None or shard[0] == 1
        guard_files = (
            [f for f in discover_whole_tree_guard_files() if f not in set(affected_files)] if carries_guards else []
        )
        if args.keyword:
            affected_files = [f for f in affected_files if args.keyword in f.stem]
            guard_files = [f for f in guard_files if args.keyword in f.stem]
        files = shard_files(affected_files, *shard, durations=shard_durations or None) if shard else affected_files
        if guard_files:
            print(f"Including {len(guard_files)} whole-tree guard test file(s) regardless of the diff")
        files = sorted(set(files) | set(guard_files))
        if not files:
            _report_empty_selection(shard, context="affected ", base=args.affected)
            sys.exit(0)
        shard_label = f" [shard {shard[0]}/{shard[1]}]" if shard else ""
        print(f"Running {len(files)} affected test files{shard_label} (each in its own process)")
        print(f"{'=' * 60}")
        if workers > 1:
            code = run_parallel(
                files,
                extra_args,
                workers,
                args.fail_fast,
                args.coverage,
                recorded_durations=recorded_durations,
            )
        else:
            code = run_sequential(
                files,
                extra_args,
                args.fail_fast,
                args.coverage,
                recorded_durations=recorded_durations,
            )
        if recorded_durations is not None:
            write_shard_durations(durations_path, recorded_durations, merge=True)
            print(f"Wrote {len(recorded_durations)} durations to {durations_path}")
        if args.coverage:
            _finalize_coverage()
        sys.exit(code)

    if targets:
        files = dedupe_paths(targets)
        if args.keyword:
            files = [f for f in files if args.keyword in f.name]
    else:
        test_dir = Path(args.test_dir)
        if not test_dir.exists():
            print(f"Test directory not found: {test_dir}")
            sys.exit(1)
        files = discover_test_files(test_dir, args.keyword)

    if shard is not None:
        files = shard_files(files, *shard, durations=shard_durations or None)
    if not files:
        _report_empty_selection(shard, context="")
        sys.exit(0)

    mode = f"parallel ({workers} workers)" if workers > 1 else "sequential"
    shard_label = f" [shard {shard[0]}/{shard[1]}]" if shard else ""
    print(f"Running {len(files)} test files{shard_label} {mode} (each in its own process)")
    print(f"{'=' * 60}")

    if workers > 1:
        code = run_parallel(
            files,
            extra_args,
            workers,
            args.fail_fast,
            args.coverage,
            recorded_durations=recorded_durations,
        )
    else:
        code = run_sequential(
            files,
            extra_args,
            args.fail_fast,
            args.coverage,
            recorded_durations=recorded_durations,
        )

    if recorded_durations is not None:
        write_shard_durations(durations_path, recorded_durations, merge=True)
        print(f"Wrote {len(recorded_durations)} durations to {durations_path}")

    if args.coverage:
        _finalize_coverage()

    sys.exit(code)


def _finalize_coverage() -> None:
    """Combine per-subprocess coverage data and emit coverage.json."""
    try:
        sp.run(
            [sys.executable, "-m", "coverage", "combine"],
            check=False,
            capture_output=True,
        )
        sp.run(
            [sys.executable, "-m", "coverage", "json", "-o", "coverage.json"],
            check=False,
            capture_output=True,
        )
        if Path("coverage.json").exists():
            try:
                data: object = json.loads(Path("coverage.json").read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return
                root = cast("dict[str, object]", data)
                totals_raw = root.get("totals")
                if not isinstance(totals_raw, dict):
                    return
                totals = cast("dict[str, object]", totals_raw)
                pct = totals.get("percent_covered")
                if isinstance(pct, int | float | str):
                    print(f"\nCoverage: {float(pct):.2f}%")
            except (json.JSONDecodeError, OSError, ValueError):
                pass
    except (OSError, sp.SubprocessError) as exc:
        print(f"  WARNING: coverage finalization failed: {exc}")


if __name__ == "__main__":
    main()
