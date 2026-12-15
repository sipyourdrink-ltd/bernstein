"""A gate whose command is not installed must not read as failing evidence.

`_run_command` used to collapse every non-zero exit into `(False, output)`, so a
gate configured with a tool that is not on PATH reported the same way a gate
that ran and found real problems does: a lint failure. The two call for opposite
responses -- one is a defect in the diff, the other is a defect in the machine --
and an operator reading the run has no way to tell them apart.

Exit code 127 is the shell's answer for "command not found", so it is the one
signal that separates them. These tests pin both halves: that the code survives
the return path at all, and that the gate runner turns it into a distinct status
rather than a failure.

The runner returns one shape, always ``(ok, detail, exit_code)``. Handing back
two values for an ordinary failure and three for a 127 made every caller
re-derive the shape before it could read anything, and the dead-code gate did
not - it unpacked two and would have raised on the very exit code this change
exists to report. One shape is what makes the signal safe to consume.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from bernstein.core.quality.quality_gates import NO_EXIT_CODE, _run_command


def test_missing_command_returns_its_exit_code(tmp_path: Path) -> None:
    """The exit code a real process produced must survive the return.

    POSIX shells report 127; cmd.exe reports 1. Both must pass through intact
    so that _command_is_missing can classify them downstream.
    """
    ok, _detail, exit_code = _run_command("definitely-not-a-real-binary-4548", tmp_path, 30)
    assert ok is False
    assert exit_code != NO_EXIT_CODE, "a process ran and produced this code"
    assert exit_code != 0


def test_an_ordinary_failure_reports_its_own_exit_code(tmp_path: Path) -> None:
    """A non-zero exit that is not 127 must be distinguishable from one that is."""
    ok, _detail, exit_code = _run_command(f'{sys.executable} -c "import sys; sys.exit(3)"', tmp_path, 30)
    assert ok is False
    assert exit_code == 3, "an ordinary failure must carry its own code, not 127 and not a placeholder"


def test_a_command_that_succeeds_reports_zero(tmp_path: Path) -> None:
    ok, _detail, exit_code = _run_command(f'{sys.executable} -c "import sys; sys.exit(0)"', tmp_path, 30)
    assert ok is True
    assert exit_code == 0


def test_every_return_path_carries_an_exit_code(tmp_path: Path) -> None:
    """Including the paths where no process ever reported one.

    A timeout kill and an OS-level spawn failure have no exit code of their own.
    They still return three values, because a caller that has to ask how many it
    got is a caller that will one day forget to ask - which is exactly how the
    dead-code gate ended up unpacking two.
    """
    ok, detail, exit_code = _run_command(f'{sys.executable} -c "import time; time.sleep(5)"', tmp_path, 1)
    assert ok is False
    assert detail.startswith("Timed out")
    assert exit_code == NO_EXIT_CODE


def test_gate_runner_reports_a_missing_command_as_command_not_found(tmp_path: Path) -> None:
    """The user-visible half: status is `command_not_found`, not `fail`.

    Driven through the real `_run_command_gate` rather than a stub, because the
    defect was in how the runner interpreted the return value -- a test against
    a fake would have passed the whole time the bug was shipping.
    """
    from bernstein.core.quality.gate_pipeline import GatePipelineStep
    from bernstein.core.quality.gate_runner import GateRunner
    from bernstein.core.quality.quality_gates import QualityGatesConfig

    runner = GateRunner(QualityGatesConfig(), tmp_path)
    step = GatePipelineStep(name="lint", required=True)

    result = asyncio.run(runner._run_command_gate(step, "definitely-not-a-real-binary-4548", tmp_path, 30))

    assert result.status == "command_not_found", (
        f"a gate whose tool is not installed reported {result.status!r}; "
        "that is indistinguishable from the tool running and finding problems"
    )
    assert "Command not found" in result.details
    assert result.blocked is True, "a required gate that could not run must still block"


def test_command_is_missing_recognizes_cmd_exe_not_recognized() -> None:
    """Windows shape: cmd.exe exits 1 with this exact stderr."""
    from bernstein.core.quality.gate_runner import _command_is_missing

    detail = (
        "'bernstein-definitely-not-a-real-binary-xyz' is not recognized as an "
        "internal or external command,\r\noperable program or batch file.\r\n"
    )
    assert _command_is_missing(1, detail) is True


def test_command_is_missing_recognizes_posix_command_not_found() -> None:
    """POSIX shape: /bin/sh exits 127 with this on stderr."""
    from bernstein.core.quality.gate_runner import _command_is_missing

    assert _command_is_missing(127, "/bin/sh: line 1: foo: command not found") is True
    # The regex is the fallback for tools that exit with their own code
    # (e.g. `python -m <missing>`, which exits 1 with `No module named` on stderr).
    assert _command_is_missing(1, "/usr/bin/python3: No module named vulture") is True


def test_command_is_missing_does_not_fire_on_real_failures() -> None:
    """A gate that ran and found problems must not be classified as missing."""
    from bernstein.core.quality.gate_runner import _command_is_missing

    assert _command_is_missing(1, "ruff: 3 errors found") is False
    assert _command_is_missing(2, "tests/test_foo.py::test_bar FAILED") is False
    assert _command_is_missing(1, "assertion failed: 5 != 7") is False


def test_command_is_missing_does_not_fire_on_a_module_not_found_traceback() -> None:
    """An import failure inside a script that ran is not "the tool is absent"."""
    from bernstein.core.quality.gate_runner import _command_is_missing

    traceback = (
        "Traceback (most recent call last):\n"
        '  File "<string>", line 1, in <module>\n'
        "ModuleNotFoundError: No module named 'not_there_yet'\n"
    )
    assert _command_is_missing(1, traceback) is False


def test_gate_runner_does_not_classify_a_passing_command_as_missing(tmp_path: Path) -> None:
    """An exit-0 command is `pass`, even if its output mentions `No module named`."""
    from bernstein.core.quality.gate_pipeline import GatePipelineStep
    from bernstein.core.quality.gate_runner import GateRunner
    from bernstein.core.quality.quality_gates import QualityGatesConfig

    runner = GateRunner(QualityGatesConfig(), tmp_path)
    step = GatePipelineStep(name="lint", required=True)

    script = tmp_path / "lint.py"
    script.write_text("print('All checks passed (optional plugin skipped: No module named foo)')\n")
    result = asyncio.run(runner._run_command_gate(step, f'{sys.executable} "{script}"', tmp_path, 30))

    assert result.status == "pass", (
        f"a passing command was reported as {result.status!r}; the classifier preempted the success branch"
    )
    assert result.blocked is False


def test_gate_runner_does_not_classify_a_module_not_found_traceback_as_command_not_found(
    tmp_path: Path,
) -> None:
    """A tool that ran and hit a broken import is `fail`, not `command_not_found`."""
    from bernstein.core.quality.gate_pipeline import GatePipelineStep
    from bernstein.core.quality.gate_runner import GateRunner
    from bernstein.core.quality.quality_gates import QualityGatesConfig

    runner = GateRunner(QualityGatesConfig(), tmp_path)
    step = GatePipelineStep(name="coverage", required=False)

    result = asyncio.run(runner._run_command_gate(step, f'{sys.executable} -c "import not_there_yet"', tmp_path, 30))

    assert result.status == "fail", (
        f"a real import failure was reported as {result.status!r}; the operator would be told the tool was absent"
    )
