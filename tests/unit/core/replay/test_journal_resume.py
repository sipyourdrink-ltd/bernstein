"""Continuation of a journal with a read ceiling or a known file identity."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bernstein.core.replay import journal
from bernstein.core.replay.journal import EventJournal, UnsafeJournalError


def _identity(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_dev, st.st_ino


def test_resume_at_byte_limit_continues_the_verified_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Even a mutation that writes to a relative filename stays inside the fixture.
    monkeypatch.chdir(tmp_path)
    original = EventJournal("run", tmp_path)
    original.record("started")
    size = original.path.stat().st_size
    with pytest.raises(UnsafeJournalError, match="read cap"):
        EventJournal.resume("run", tmp_path, max_bytes=size - 1)

    resumed = EventJournal.resume(
        "run",
        tmp_path,
        expected_inode=_identity(original.path),
        expected_run_dir_inode=_identity(original.path.parent),
        max_bytes=size,
    )
    assert resumed.head() == original.head()
    resumed.record("finished")
    verified = resumed.verify()
    assert verified.chain_consistent
    assert verified.count == 2
    assert verified.head == resumed.head()


def test_resume_default_ceiling_only_applies_with_identity_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert journal.MAX_JOURNAL_READ_BYTES == 64 * 1024 * 1024
    original = EventJournal("run", tmp_path)
    original.record("started")
    monkeypatch.setattr(journal, "MAX_JOURNAL_READ_BYTES", 1)

    assert EventJournal.resume("run", tmp_path).head() == original.head()
    with pytest.raises(UnsafeJournalError, match="read cap"):
        EventJournal.resume("run", tmp_path, expected_inode=_identity(original.path))
    with pytest.raises(UnsafeJournalError, match="read cap"):
        EventJournal.resume("run", tmp_path, expected_run_dir_inode=_identity(original.path.parent))


def test_resume_requires_the_expected_file_even_when_its_directory_is_absent(tmp_path: Path) -> None:
    original = EventJournal("run", tmp_path)
    original.record("started")
    with pytest.raises(UnsafeJournalError):
        EventJournal.resume("other", tmp_path, expected_inode=_identity(original.path))
    assert not (original.path.parent.parent / "other").exists()


def test_new_strict_journal_can_start_without_ancestors(tmp_path: Path) -> None:
    first = EventJournal.resume("run", tmp_path / "new", must_not_exist=True)
    first.record("started")
    assert first.verify().count == 1
    with pytest.raises(UnsafeJournalError):
        EventJournal.resume("run", tmp_path / "new", must_not_exist=True)


def test_resume_refuses_another_file_identity(tmp_path: Path) -> None:
    first = EventJournal("first", tmp_path)
    second = EventJournal("second", tmp_path)
    first.record("started")
    second.record("started")

    with pytest.raises(UnsafeJournalError):
        EventJournal.resume("second", tmp_path, expected_inode=_identity(first.path))


def test_reader_enforces_a_byte_ceiling_on_the_stream(tmp_path: Path) -> None:
    """Read an ordinary descriptor without a size preflight."""
    path = tmp_path / "events"
    path.write_bytes(b"abc")
    with pytest.raises(UnsafeJournalError, match="read cap"):
        journal._read_bounded_fd_bytes(os.open(path, os.O_RDONLY), 2, path)


def test_resume_keeps_the_last_external_seal_until_finalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = b"k" * 32
    monkeypatch.setattr("bernstein.core.security.audit.load_audit_key", lambda: key)
    first = EventJournal("run", tmp_path)
    first.record("started")
    assert journal.read_sealed_journal_head(run_id="run", sdd_dir=tmp_path) is None
    journal.seal_journal_into_spine(first, lineage_root=tmp_path / "lineage", hmac_key=key, actor="test")

    resumed = EventJournal.resume("run", tmp_path)
    resumed.record("finished")
    assert resumed.head() != first.head()
    assert journal.read_sealed_journal_head(run_id="run", sdd_dir=tmp_path) == first.head()


@pytest.mark.parametrize("symlink, attributes", [(True, 0), (False, stat.FILE_ATTRIBUTE_REPARSE_POINT)])
def test_journal_classifies_link_metadata(tmp_path: Path, symlink: bool, attributes: int) -> None:
    """The same classification applies when a platform reports only file attributes."""
    metadata = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=attributes)
    with (
        patch.object(Path, "is_symlink", return_value=symlink),
        patch.object(Path, "lstat", return_value=metadata),
    ):
        assert journal.is_symlink_or_reparse_point(tmp_path / "entry")


def test_unreadable_journal_does_not_report_a_cached_count(tmp_path: Path) -> None:
    current = EventJournal("run", tmp_path)
    current.record("started")
    current.record("finished")
    assert current.event_count() == 2
    with patch.object(Path, "lstat", side_effect=PermissionError):
        assert current.event_count() == 0
    assert current.event_count() == 2


def test_resume_checks_link_count_on_read_and_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Model a filesystem reporting two links without creating any links."""
    original = EventJournal("run", tmp_path)
    original.record("started")
    before = original.path.read_bytes()
    identity = _identity(original.path)
    fstat = os.fstat

    def with_extra_link(fd: int) -> os.stat_result:
        current = fstat(fd)
        if (current.st_dev, current.st_ino) != identity:
            return current
        values = list(current)
        values[stat.ST_NLINK] = 2
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", with_extra_link)
    with pytest.raises(UnsafeJournalError):
        EventJournal.resume("run", tmp_path)
    with pytest.raises(UnsafeJournalError):
        original.record("finished")
    assert original.path.read_bytes() == before
