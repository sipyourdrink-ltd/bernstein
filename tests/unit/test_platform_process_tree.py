"""Process-tree lifecycle platform layer (issue #2367).

Covers the cross-platform process supervision surface:

* ``process_group_popen_kwargs`` - the deterministic projection of the
  current platform onto ``subprocess.Popen`` spawn keywords.
* ``reap_process_group`` - the TERM -> poll -> KILL escalation that returns
  a structured :class:`ProcessReapReceipt` instead of a bare bool, so every
  reap can be mirrored into the audit chain.
* ``WindowsJobObject`` - Job Object supervision primitives that replace
  POSIX process groups on Windows.  Inert on POSIX; exercised here through
  a mocked kernel32 so the Windows branches are covered on every OS.
* ``CLIAdapter.kill`` returning the reap receipt to its caller.
"""

from __future__ import annotations

import signal
import subprocess
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.platform_compat import (
    IS_WINDOWS,
    ProcessReapReceipt,
    WindowsJobObject,
    kill_process_group_graceful,
    process_group_alive,
    process_group_popen_kwargs,
    reap_owned_process_tree,
    reap_process_group,
)

_PC = "bernstein.core.config.platform_compat"


# ---------------------------------------------------------------------------
# process_group_popen_kwargs
# ---------------------------------------------------------------------------


class TestProcessGroupPopenKwargs:
    def test_posix_uses_start_new_session(self) -> None:
        if IS_WINDOWS:
            pytest.skip("POSIX projection asserted under mock below")
        assert process_group_popen_kwargs() == {"start_new_session": True}

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_windows_uses_new_process_group_flag(self) -> None:
        kwargs = process_group_popen_kwargs()
        assert "start_new_session" not in kwargs
        expected = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        assert kwargs == {"creationflags": expected}

    @patch(f"{_PC}.IS_WINDOWS", False)
    def test_projection_is_deterministic(self) -> None:
        """Two calls on the same platform produce identical kwargs."""
        assert process_group_popen_kwargs() == process_group_popen_kwargs()

    def test_kwargs_accepted_by_popen(self) -> None:
        """The projected kwargs must spawn a real process on this platform."""
        import sys

        proc = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **process_group_popen_kwargs(),  # type: ignore[arg-type]
        )
        assert proc.wait(timeout=30) == 0


# ---------------------------------------------------------------------------
# reap_process_group -> ProcessReapReceipt
# ---------------------------------------------------------------------------


class TestReapProcessGroup:
    def test_invalid_pgid_receipt(self) -> None:
        receipt = reap_process_group(0)
        assert receipt.delivered is False
        assert receipt.escalated is False
        assert receipt.pgid == 0

    def test_undeliverable_term_receipt(self) -> None:
        with patch(f"{_PC}.kill_process_group", return_value=False) as mock_kpg:
            receipt = reap_process_group(12345)
        assert receipt.delivered is False
        assert receipt.escalated is False
        mock_kpg.assert_called_once_with(12345, signal.SIGTERM)

    def test_clean_exit_receipt(self) -> None:
        alive = iter([True, False])
        with (
            patch(f"{_PC}.kill_process_group", return_value=True) as mock_kpg,
            patch(f"{_PC}.process_group_alive", side_effect=lambda _pid: next(alive, False)),
        ):
            receipt = reap_process_group(12345, grace_seconds=1.0, poll_interval=0.01)
        assert receipt.delivered is True
        assert receipt.escalated is False
        assert mock_kpg.call_count == 1

    def test_escalation_receipt(self) -> None:
        with (
            patch(f"{_PC}.kill_process_group", return_value=True) as mock_kpg,
            patch(f"{_PC}.process_group_alive", return_value=True),
        ):
            receipt = reap_process_group(12345, grace_seconds=0.05, poll_interval=0.01)
        assert receipt.delivered is True
        assert receipt.escalated is True
        assert mock_kpg.call_count == 2
        # First TERM, then the platform force-kill signal.
        assert mock_kpg.call_args_list[0].args == (12345, signal.SIGTERM)

    def test_escalates_when_group_alive_after_leader_reaped(self) -> None:
        """Leader reaped but a surviving child keeps the group alive.

        A session leader can exit while a child it spawned survives; the
        process group is still alive (``os.killpg(pgid, 0)`` succeeds) even
        though the lead PID is gone.  The reap must probe the whole group and
        escalate to SIGKILL rather than declaring the group dead off the lead
        PID and leaking the surviving tree (issue #2643).
        """

        def _killpg(_pgid: int, _sig: int) -> None:
            # Signal 0 is the group-liveness probe: the group is still alive.
            # SIGTERM/SIGKILL deliveries "succeed" (no raise) too.
            return None

        with (
            patch(f"{_PC}.os.killpg", side_effect=_killpg) as mock_killpg,
            # Lead PID is already reaped; a lead-PID-only check stops here.
            patch(f"{_PC}.process_alive", return_value=False),
        ):
            receipt = reap_process_group(4321, grace_seconds=0.05, poll_interval=0.01)

        assert receipt.delivered is True
        assert receipt.escalated is True
        forced = [c for c in mock_killpg.call_args_list if c.args[1] in (signal.SIGKILL, 9)]
        assert forced, "expected a SIGKILL escalation delivered to the surviving group"

    def test_posix_reap_signal_sequence_is_unchanged(self) -> None:
        """POSIX still reaps with exactly TERM -> poll -> KILL on the group.

        The pid-reuse pin the Windows reap needs must stay inert here: a
        POSIX reap targets a process *group*, and the kernel does not recycle
        a group id while the group still has members, so the guard has
        nothing to add and must not perturb the syscall sequence.

        Only signals that can affect the group are pinned.  Signal 0 sends
        nothing, so the confirmation probe after the force tier is free to
        exist; a fourth *delivering* signal, or one aimed anywhere but the
        group, is what a regression looks like.
        """
        if IS_WINDOWS:
            pytest.skip("POSIX sequence")
        sent: list[tuple[int, int]] = []

        def _killpg(pgid: int, sig: int) -> None:
            sent.append((pgid, sig))

        with patch(f"{_PC}.os.killpg", side_effect=_killpg):
            receipt = reap_process_group(4321, grace_seconds=0.05, poll_interval=0.01)

        delivering = [(pgid, sig) for pgid, sig in sent if sig != 0]
        # TERM first, liveness probes with signal 0 in between, KILL last.
        assert sent[0] == (4321, signal.SIGTERM)
        assert delivering == [(4321, signal.SIGTERM), (4321, signal.SIGKILL)]
        assert {sig for _pgid, sig in sent} == {signal.SIGTERM, signal.SIGKILL, 0}
        assert {pgid for pgid, _sig in sent} == {4321}
        assert receipt.method == "posix_process_group"
        assert receipt.delivered is True
        assert receipt.escalated is True
        # The mocked killpg answers every probe, so the group was never
        # observed to go away.  A delivered SIGKILL guarantees it will, but
        # that is a guarantee about the future, not an observation, so the
        # receipt reports the escalation and confirms nothing.
        assert receipt.confirmed_dead is False

    def test_unsignalable_group_is_never_reported_confirmed_dead(self) -> None:
        """F4 regression: EPERM means alive, in confirmation as well as escalation.

        ``process_group_alive`` maps EPERM to "alive" because a member
        exists we may not signal.  The confirmation probe has to agree: a
        group that refuses our SIGKILL with EPERM is the one case where the
        force tier provably did *not* land, so certifying it dead is the
        worst available answer.  Fails if the confirmation probe treats any
        OSError as an exit.

        Measured errno behaviour that rules out the cheaper reading: on
        macOS an unreaped group of exited processes also answers EPERM, and
        on Linux it answers success, so neither reply distinguishes "exited
        but unreaped" from "running and out of reach".
        """
        if IS_WINDOWS:
            pytest.skip("POSIX semantics")
        attempted: list[int] = []

        def _killpg(_pgid: int, sig: int) -> None:
            attempted.append(sig)
            if sig == signal.SIGTERM:
                return  # the group accepted TERM
            raise PermissionError(1, "Operation not permitted")

        with patch(f"{_PC}.os.killpg", side_effect=_killpg):
            receipt = reap_process_group(4321, grace_seconds=0.05, poll_interval=0.01)

        assert signal.SIGKILL in attempted or 9 in attempted
        assert receipt.delivered is True
        assert receipt.escalated is True
        # The group refused the force kill and is still there.
        assert receipt.confirmed_dead is False
        assert receipt.already_gone is False

    def test_vanished_group_is_confirmed_dead(self) -> None:
        """The other half of F4: ESRCH is a real observation and still counts.

        Guards against over-correcting into a receipt that can never
        confirm anything.
        """
        if IS_WINDOWS:
            pytest.skip("POSIX semantics")

        def _killpg(_pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM:
                return
            raise ProcessLookupError(3, "No such process")

        with patch(f"{_PC}.os.killpg", side_effect=_killpg):
            receipt = reap_process_group(4321, grace_seconds=0.05, poll_interval=0.01)

        assert receipt.delivered is True
        assert receipt.confirmed_dead is True

    def test_posix_already_exited_group_reports_the_guarantee(self) -> None:
        """A group that is simply gone is a confirmed reap, not a failure."""
        if IS_WINDOWS:
            pytest.skip("POSIX semantics")
        with patch(f"{_PC}.os.killpg", side_effect=ProcessLookupError):
            receipt = reap_process_group(4321, grace_seconds=0.05, poll_interval=0.01)
        assert receipt.delivered is False
        assert receipt.escalated is False
        assert receipt.already_gone is True
        assert receipt.confirmed_dead is True

    def test_receipt_details_projection(self) -> None:
        """to_details() is a deterministic dict projection of the receipt."""
        receipt = ProcessReapReceipt(
            pgid=42,
            os_name="linux",
            method="posix_process_group",
            delivered=True,
            escalated=False,
            grace_seconds=3.0,
        )
        details = receipt.to_details()
        assert details == {
            "pgid": 42,
            "os_name": "linux",
            "method": "posix_process_group",
            "delivered": True,
            "escalated": False,
            "grace_seconds": 3.0,
            "already_gone": False,
            "confirmed_dead": False,
        }
        # Frozen dataclass: two identical receipts project identically.
        assert (
            details
            == ProcessReapReceipt(
                pgid=42,
                os_name="linux",
                method="posix_process_group",
                delivered=True,
                escalated=False,
                grace_seconds=3.0,
            ).to_details()
        )

    def test_receipt_method_names_platform(self) -> None:
        with patch(f"{_PC}.kill_process_group", return_value=False):
            receipt = reap_process_group(999)
        if IS_WINDOWS:
            assert receipt.method == "windows_process_tree"
        else:
            assert receipt.method == "posix_process_group"

    def test_graceful_wrapper_matches_receipt(self) -> None:
        """kill_process_group_graceful stays a bool projection of the receipt."""
        with patch(f"{_PC}.kill_process_group", return_value=False):
            assert kill_process_group_graceful(12345) is False
        alive = iter([False])
        with (
            patch(f"{_PC}.kill_process_group", return_value=True),
            patch(f"{_PC}.process_group_alive", side_effect=lambda _pid: next(alive, False)),
        ):
            assert kill_process_group_graceful(12345, grace_seconds=0.1, poll_interval=0.01) is True


# ---------------------------------------------------------------------------
# process_group_alive
# ---------------------------------------------------------------------------


class TestProcessGroupAlive:
    def test_nonpositive_pgid_is_dead(self) -> None:
        assert process_group_alive(0) is False
        assert process_group_alive(-1) is False

    def test_group_alive_when_killpg_succeeds(self) -> None:
        with patch(f"{_PC}.os.killpg", return_value=None) as mock_killpg:
            assert process_group_alive(4321) is True
        mock_killpg.assert_called_once_with(4321, 0)

    def test_group_dead_on_esrch(self) -> None:
        # ProcessLookupError is the ESRCH mapping: no members left in the group.
        with patch(f"{_PC}.os.killpg", side_effect=ProcessLookupError):
            assert process_group_alive(4321) is False

    def test_group_alive_on_eperm(self) -> None:
        # PermissionError (EPERM) means a process exists we may not signal.
        with patch(f"{_PC}.os.killpg", side_effect=PermissionError):
            assert process_group_alive(4321) is True

    def test_generic_oserror_is_dead(self) -> None:
        with patch(f"{_PC}.os.killpg", side_effect=OSError):
            assert process_group_alive(4321) is False

    def test_windows_falls_back_to_pid_check(self) -> None:
        with (
            patch(f"{_PC}.IS_WINDOWS", True),
            patch(f"{_PC}.process_alive", return_value=True) as mock_alive,
        ):
            assert process_group_alive(4321) is True
        mock_alive.assert_called_once_with(4321)


# ---------------------------------------------------------------------------
# WindowsJobObject
# ---------------------------------------------------------------------------


class TestWindowsJobObject:
    def test_unavailable_on_posix(self) -> None:
        if IS_WINDOWS:
            pytest.skip("availability asserted on POSIX")
        assert WindowsJobObject.available() is False

    def test_create_raises_on_posix(self) -> None:
        if IS_WINDOWS:
            pytest.skip("POSIX misuse guard")
        job = WindowsJobObject()
        with pytest.raises(RuntimeError):
            job.create()

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_create_configures_kill_on_close(self) -> None:
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 1234
        kernel32.SetInformationJobObject.return_value = 1
        with patch(f"{_PC}._win_kernel32", return_value=kernel32):
            job = WindowsJobObject()
            assert job.create() is True
        kernel32.CreateJobObjectW.assert_called_once()
        kernel32.SetInformationJobObject.assert_called_once()

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_create_failure_returns_false(self) -> None:
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 0
        with patch(f"{_PC}._win_kernel32", return_value=kernel32):
            job = WindowsJobObject()
            assert job.create() is False

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_assign_opens_and_assigns_process(self) -> None:
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 1234
        kernel32.SetInformationJobObject.return_value = 1
        kernel32.OpenProcess.return_value = 555
        kernel32.AssignProcessToJobObject.return_value = 1
        with patch(f"{_PC}._win_kernel32", return_value=kernel32):
            job = WindowsJobObject()
            assert job.create() is True
            assert job.assign(4321) is True
        kernel32.OpenProcess.assert_called_once()
        kernel32.AssignProcessToJobObject.assert_called_once_with(1234, 555)
        kernel32.CloseHandle.assert_called_with(555)

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_assign_without_create_returns_false(self) -> None:
        kernel32 = MagicMock()
        with patch(f"{_PC}._win_kernel32", return_value=kernel32):
            job = WindowsJobObject()
            assert job.assign(4321) is False
        kernel32.OpenProcess.assert_not_called()

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_terminate_kills_whole_tree(self) -> None:
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 1234
        kernel32.SetInformationJobObject.return_value = 1
        kernel32.TerminateJobObject.return_value = 1
        with patch(f"{_PC}._win_kernel32", return_value=kernel32):
            job = WindowsJobObject()
            assert job.create() is True
            assert job.terminate() is True
        kernel32.TerminateJobObject.assert_called_once()
        assert kernel32.TerminateJobObject.call_args.args[0] == 1234

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_close_releases_handle(self) -> None:
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 1234
        kernel32.SetInformationJobObject.return_value = 1
        with patch(f"{_PC}._win_kernel32", return_value=kernel32):
            job = WindowsJobObject()
            assert job.create() is True
            job.close()
            # Second close is a no-op.
            job.close()
        kernel32.CloseHandle.assert_called_once_with(1234)

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_context_manager_closes(self) -> None:
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 1234
        kernel32.SetInformationJobObject.return_value = 1
        with patch(f"{_PC}._win_kernel32", return_value=kernel32):
            with WindowsJobObject() as job:
                assert job.create() is True
        kernel32.CloseHandle.assert_called_once_with(1234)


# ---------------------------------------------------------------------------
# CLIAdapter.kill returns the reap receipt
# ---------------------------------------------------------------------------


class TestAdapterKillReceipt:
    def test_base_kill_returns_receipt(self) -> None:
        from bernstein.adapters.base import CLIAdapter

        class _Stub(CLIAdapter):
            def spawn(self, *args: object, **kwargs: object) -> object:  # type: ignore[override]
                raise NotImplementedError

            def name(self) -> str:
                return "stub"

        with patch(f"{_PC}.kill_process_group", return_value=False):
            receipt = _Stub().kill(31337)
        assert isinstance(receipt, ProcessReapReceipt)
        assert receipt.pgid == 31337
        assert receipt.delivered is False


# ---------------------------------------------------------------------------
# reap_owned_process_tree
# ---------------------------------------------------------------------------


class TestReapOwnedProcessTree:
    @pytest.mark.skipif(IS_WINDOWS, reason="POSIX session-leader zombie reap")
    def test_posix_graceful_exit_reaps_zombie_leader_without_sigkill(self) -> None:
        """Polling proc.poll() clears the zombie leader so SIGTERM confirms exit without SIGKILL."""
        import sys

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **process_group_popen_kwargs(),  # type: ignore[arg-type]
        )
        receipt = reap_owned_process_tree(proc, grace_seconds=0.8, confirm_seconds=0.3, poll_interval=0.02)
        assert receipt.delivered is True
        assert receipt.escalated is False
        assert receipt.confirmed_dead is True
        assert proc.returncode is not None

    @pytest.mark.skipif(IS_WINDOWS, reason="POSIX caller-pgid safety guard")
    def test_posix_refuses_caller_own_pgid(self) -> None:
        """Never signals pgid <= 1 or the caller's own process group."""
        import os

        fake_proc = MagicMock()
        fake_proc.pid = os.getpgrp()
        fake_proc.returncode = None
        with patch(f"{_PC}.kill_process_group") as mock_kpg:
            receipt = reap_owned_process_tree(fake_proc)
        mock_kpg.assert_not_called()
        assert receipt.delivered is False
        assert receipt.confirmed_dead is False

    @pytest.mark.skipif(IS_WINDOWS, reason="POSIX already-reaped leader pgid reuse guard")
    def test_posix_refuses_already_reaped_leader_to_prevent_pgid_reuse(self) -> None:
        """B1: once proc.returncode is set, pgid is unpinned and must never be signalled."""
        fake_proc = MagicMock()
        fake_proc.pid = 54321
        fake_proc.returncode = 0
        with patch(f"{_PC}.kill_process_group") as mock_kpg:
            receipt = reap_owned_process_tree(fake_proc)
        mock_kpg.assert_not_called()
        assert receipt.delivered is False
        assert receipt.escalated is False
        assert receipt.already_gone is False
        assert receipt.confirmed_dead is False

    @pytest.mark.skipif(IS_WINDOWS, reason="POSIX SIGTERM-before-poll ordering")
    def test_posix_sends_sigterm_before_polling_leader(self) -> None:
        """B1: SIGTERM must be delivered while the unreaped leader still pins pgid."""
        events: list[str] = []
        fake_proc = MagicMock()
        fake_proc.pid = 54321
        fake_proc.returncode = None

        def _poll() -> int:
            events.append("poll")
            fake_proc.returncode = -15
            return -15

        fake_proc.poll.side_effect = _poll

        def _kpg(_pgid: int, sig: int) -> bool:
            events.append(f"killpg:{int(sig)}")
            return True

        with (
            patch(f"{_PC}.kill_process_group", side_effect=_kpg),
            patch(f"{_PC}._group_observed_gone", return_value=True),
        ):
            receipt = reap_owned_process_tree(fake_proc, grace_seconds=0.2, poll_interval=0.01)

        assert events[0] == f"killpg:{int(signal.SIGTERM)}"
        assert "poll" in events[1:]
        assert receipt.delivered is True
        assert receipt.escalated is False
        assert receipt.confirmed_dead is True

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_windows_terminates_assigned_job_and_polls_active_processes_to_zero(self) -> None:
        """B4: assigned Job Object terminates surviving grandchildren and confirms ActiveProcesses == 0."""
        fake_proc = MagicMock()
        fake_proc.pid = 7788
        fake_proc.returncode = 0
        fake_proc.poll.return_value = 0

        lead_receipt = ProcessReapReceipt(
            pgid=7788,
            os_name="windows",
            method="windows_process_tree",
            delivered=False,
            escalated=False,
            grace_seconds=0.5,
            already_gone=True,
            confirmed_dead=True,
        )
        active_counts = iter([2, 1, 0])

        def _query_job(_handle: int, _cls: int, info_ptr: object, _size: int, _ret: object) -> int:
            import ctypes

            # ActiveProcesses is at byte offset 40 in JOBOBJECT_BASIC_ACCOUNTING_INFORMATION:
            # 4 * int64 (32 bytes) + 2 * uint32 (8 bytes) = 40.
            addr = ctypes.addressof(info_ptr._obj)  # type: ignore[attr-defined]
            ctypes.c_uint32.from_address(addr + 40).value = next(active_counts, 0)
            return 1

        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 9001
        kernel32.SetInformationJobObject.return_value = 1
        kernel32.OpenProcess.return_value = 4444
        kernel32.AssignProcessToJobObject.return_value = 1
        kernel32.TerminateJobObject.return_value = 1
        kernel32.QueryInformationJobObject.side_effect = _query_job
        with (
            patch(f"{_PC}._win_kernel32", return_value=kernel32),
            patch(f"{_PC}.reap_process_group", return_value=lead_receipt),
        ):
            with WindowsJobObject() as job:
                assert job.create() is True
                assert job.assign(7788) is True
                receipt = reap_owned_process_tree(
                    fake_proc, job=job, grace_seconds=0.1, confirm_seconds=0.2, poll_interval=0.01
                )
        kernel32.TerminateJobObject.assert_called_once_with(9001, 1)
        assert receipt.delivered is True
        assert receipt.escalated is True
        assert receipt.confirmed_dead is True

        # Conversely, if ActiveProcesses remains > 0 after confirm_seconds, confirmed_dead stays False.
        stuck_counts = iter([2, 2, 2, 2, 2, 2])

        def _stuck_query(_handle: int, _cls: int, info_ptr: object, _size: int, _ret: object) -> int:
            info_ptr._obj.ActiveProcesses = next(stuck_counts, 2)  # type: ignore[attr-defined]
            return 1

        kernel32.QueryInformationJobObject.side_effect = _stuck_query
        with (
            patch(f"{_PC}._win_kernel32", return_value=kernel32),
            patch(f"{_PC}.reap_process_group", return_value=lead_receipt),
        ):
            with WindowsJobObject() as job2:
                assert job2.create() is True
                assert job2.assign(7788) is True
                stuck_receipt = reap_owned_process_tree(
                    fake_proc, job=job2, grace_seconds=0.02, confirm_seconds=0.03, poll_interval=0.01
                )
        assert stuck_receipt.escalated is True
        assert stuck_receipt.confirmed_dead is False

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_windows_unassigned_or_missing_job_fails_closed_after_leader_exit(self) -> None:
        """B4 Probe 4: failed job.assign() or missing job must never certify confirmed_dead after leader exit."""
        fake_proc = MagicMock()
        fake_proc.pid = 7788
        fake_proc.returncode = 0
        fake_proc.poll.return_value = 0

        lead_receipt = ProcessReapReceipt(
            pgid=7788,
            os_name="windows",
            method="windows_process_tree",
            delivered=False,
            escalated=False,
            grace_seconds=0.5,
            already_gone=True,
            confirmed_dead=True,
        )
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 9001
        kernel32.SetInformationJobObject.return_value = 1
        kernel32.OpenProcess.return_value = 0  # job.assign() fails
        kernel32.TerminateJobObject.return_value = 1
        with (
            patch(f"{_PC}._win_kernel32", return_value=kernel32),
            patch(f"{_PC}.reap_process_group", return_value=lead_receipt),
        ):
            with WindowsJobObject() as job:
                assert job.create() is True
                assert job.assign(7788) is False
                r_unassigned = reap_owned_process_tree(fake_proc, job=job, grace_seconds=0.05, confirm_seconds=0.05)
            r_no_job = reap_owned_process_tree(fake_proc, job=None, grace_seconds=0.05, confirm_seconds=0.05)

        kernel32.TerminateJobObject.assert_not_called()
        assert r_unassigned.confirmed_dead is False
        assert r_unassigned.delivered is False
        assert r_unassigned.escalated is False
        assert r_no_job.confirmed_dead is False

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_windows_graceful_stop_with_zero_active_processes_keeps_escalated_false(self) -> None:
        """N5: when graceful stop leaves ActiveProcesses == 0, do not call TerminateJobObject or set escalated=True."""
        fake_proc = MagicMock()
        fake_proc.pid = 7788
        fake_proc.returncode = None
        fake_proc.poll.side_effect = [None, 0, 0]

        def _poll_set() -> int | None:
            fake_proc.returncode = 0
            return 0

        fake_proc.poll.side_effect = _poll_set

        graceful_receipt = ProcessReapReceipt(
            pgid=7788,
            os_name="windows",
            method="windows_process_tree",
            delivered=True,
            escalated=False,
            grace_seconds=0.5,
            already_gone=False,
            confirmed_dead=True,
        )
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 9001
        kernel32.SetInformationJobObject.return_value = 1
        kernel32.OpenProcess.return_value = 4444
        kernel32.AssignProcessToJobObject.return_value = 1
        kernel32.QueryInformationJobObject.return_value = 1  # ActiveProcesses stays 0
        with (
            patch(f"{_PC}._win_kernel32", return_value=kernel32),
            patch(f"{_PC}.reap_process_group", return_value=graceful_receipt),
        ):
            with WindowsJobObject() as job:
                assert job.create() is True
                assert job.assign(7788) is True
                receipt = reap_owned_process_tree(fake_proc, job=job, grace_seconds=0.1, confirm_seconds=0.1)
        kernel32.TerminateJobObject.assert_not_called()
        assert receipt.delivered is True
        assert receipt.escalated is False
        assert receipt.confirmed_dead is True

    @patch(f"{_PC}.IS_WINDOWS", True)
    def test_windows_job_create_twice_closes_prior_handle_and_close_is_exception_safe(self) -> None:
        """N1: repeated create() closes prior handle; close() clears handle even if CloseHandle raises."""
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.side_effect = [1111, 2222]
        kernel32.SetInformationJobObject.return_value = 1
        with patch(f"{_PC}._win_kernel32", return_value=kernel32):
            job = WindowsJobObject()
            assert job.create() is True
            assert job.create() is True
            kernel32.CloseHandle.assert_called_once_with(1111)
            kernel32.CloseHandle.side_effect = OSError("boom")
            job.close()
            assert job.active is False
            job.close()  # must not call CloseHandle again
            assert kernel32.CloseHandle.call_count == 2
