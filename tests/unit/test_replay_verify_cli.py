"""CLI tests for ``bernstein replay --verify`` and ``--from-step`` (issue #2293)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from bernstein.cli.advanced_cmd import replay_cmd
from click.testing import CliRunner

from bernstein.core.replay.journal import JOURNAL_FILENAME, EventJournal, seal_journal_into_spine

_SEAL_KEY = b"k" * 32


def _make_journal(sdd_dir: Path, run_id: str) -> EventJournal:
    journal = EventJournal(run_id=run_id, sdd_dir=sdd_dir)
    journal.record("run_started", run_id=run_id)
    journal.record("task_claimed", task_id="T-1")
    journal.record("task_completed", task_id="T-1")
    journal.record("run_completed", run_id=run_id)
    return journal


def _sealed_journal(sdd_dir: Path, run_id: str) -> EventJournal:
    """Build a journal, finalize it, and seal its head into the lineage spine.

    Writes the HMAC key to the path the per-test ``_isolate_audit_key``
    fixture (``tests/conftest.py``) already pointed ``BERNSTEIN_AUDIT_KEY_PATH``
    at, so the CLI's read-only ``load_audit_key()`` resolves the same key the
    seal was written under.
    """
    key_path = Path(os.environ["BERNSTEIN_AUDIT_KEY_PATH"])
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(_SEAL_KEY)
    key_path.chmod(0o600)

    journal = _make_journal(sdd_dir, run_id)
    seal_journal_into_spine(
        journal,
        lineage_root=sdd_dir / "lineage",
        hmac_key=_SEAL_KEY,
        actor="orchestrator",
    )
    return journal


def test_latest_verifies_newest_run_and_its_seal_instead_of_a_task_checkpoint(tmp_path: Path) -> None:
    sdd_dir = tmp_path / ".sdd"
    latest = "20261214-103006"
    _sealed_journal(sdd_dir, latest)
    _make_journal(sdd_dir, "20261213-160000")
    EventJournal("task-abc", sdd_dir).record("retry.checkpoint", task_id="abc")
    args = ["latest", "--sdd-dir", str(sdd_dir), "--verify"]

    result = CliRunner().invoke(replay_cmd, [*args, "--as-json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["run_id"] == latest
    assert payload["count"] == 4
    assert payload["identity"] == "verified"

    text = CliRunner().invoke(replay_cmd, args)
    assert text.exit_code == 0, text.output
    assert text.output.count("Replaying latest run:") == 1
    assert f"CHAIN INTACT for {latest}" in text.output


@pytest.mark.parametrize("target", ["latest", "task-abc"])
def test_latest_falls_back_to_task_journals_and_explicit_ids_still_work(tmp_path: Path, target: str) -> None:
    sdd_dir = tmp_path / ".sdd"
    for name in ("task-xyz", "task-abc"):
        EventJournal(name, sdd_dir).record("retry.checkpoint", task_id=name)
    result = CliRunner().invoke(replay_cmd, [target, "--sdd-dir", str(sdd_dir), "--as-json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    expected = "task-xyz" if target == "latest" else target
    assert payload["run_id"] == expected
    assert [event["task_id"] for event in payload["events"]] == [expected]


def test_latest_empty_run_preserves_the_json_envelope(tmp_path: Path) -> None:
    sdd_dir = tmp_path / ".sdd"
    run_id = "20261214-103006"
    path = sdd_dir / "runs" / run_id / JOURNAL_FILENAME
    path.parent.mkdir(parents=True)
    path.touch()
    EventJournal("task-abc", sdd_dir).record("retry.checkpoint", task_id="abc")
    args = ["latest", "--sdd-dir", str(sdd_dir)]

    result = CliRunner().invoke(replay_cmd, [*args, "--as-json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"run_id": run_id, "events": []}
    text = CliRunner().invoke(replay_cmd, args)
    assert text.exit_code == 0, text.output
    assert "Replay log is empty." in text.output


def test_latest_from_step_emits_just_the_rebuilt_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Terminal wrapping must not split the head hash inside a JSON string.
    monkeypatch.setenv("COLUMNS", "32")
    sdd_dir = tmp_path / ".sdd"
    _make_journal(sdd_dir, "20261214-103006")
    EventJournal("task-abc", sdd_dir).record("retry.checkpoint", task_id="abc")
    result = CliRunner().invoke(replay_cmd, ["latest", "--sdd-dir", str(sdd_dir), "--from-step", "3", "--as-json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["step_count"] == 3


@pytest.mark.parametrize("args", [["latest", "--verify"], ["missing", "--verify"], ["missing", "--from-step", "3"]])
def test_missing_journal_returns_a_json_error(tmp_path: Path, args: list[str]) -> None:
    result = CliRunner().invoke(replay_cmd, [*args, "--sdd-dir", str(tmp_path), "--as-json"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == "journal_not_found"


def test_verify_reports_chain_consistency_without_overclaiming_identity(tmp_path: Path) -> None:
    """An unsealed journal reports an intact chain and unverifiable identity."""
    sdd_dir = tmp_path / ".sdd"
    _make_journal(sdd_dir, "run-1")

    result = CliRunner().invoke(replay_cmd, ["run-1", "--sdd-dir", str(sdd_dir), "--verify"])

    assert result.exit_code == 0
    assert "chain intact" in result.output.lower()
    assert "identity=unverifiable" in result.output.lower()


def test_verify_reports_verified_identity_for_a_sealed_untouched_run(tmp_path: Path) -> None:
    """A sealed run whose journal is untouched reports identity=verified (#4203)."""
    sdd_dir = tmp_path / ".sdd"
    _sealed_journal(sdd_dir, "run-sealed-1")

    result = CliRunner().invoke(replay_cmd, ["run-sealed-1", "--sdd-dir", str(sdd_dir), "--verify"])

    assert result.exit_code == 0
    assert "identity=verified" in result.output.lower()


def test_verify_reports_mismatch_and_nonzero_exit_when_sealed_journal_is_truncated(tmp_path: Path) -> None:
    """Truncating a sealed run's journal tail flips identity to mismatched, not unverifiable (#4203)."""
    sdd_dir = tmp_path / ".sdd"
    journal = _sealed_journal(sdd_dir, "run-sealed-2")

    lines = journal.path.read_text(encoding="utf-8").splitlines()
    journal.path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")

    result = CliRunner().invoke(replay_cmd, ["run-sealed-2", "--sdd-dir", str(sdd_dir), "--verify"])

    assert result.exit_code != 0
    assert "mismatch" in result.output.lower()
    assert "unverifiable" not in result.output.lower()


def test_verify_reports_mismatch_and_nonzero_exit_when_sealed_journal_is_extended(tmp_path: Path) -> None:
    """Appending an event after a run is sealed flips identity to mismatched (#4203)."""
    sdd_dir = tmp_path / ".sdd"
    journal = _sealed_journal(sdd_dir, "run-sealed-3")
    journal.record("task_claimed", task_id="T-2")

    result = CliRunner().invoke(replay_cmd, ["run-sealed-3", "--sdd-dir", str(sdd_dir), "--verify"])

    assert result.exit_code != 0
    assert "mismatch" in result.output.lower()
    assert "unverifiable" not in result.output.lower()


def test_verify_reports_first_divergent_step(tmp_path: Path) -> None:
    """--verify flags the exact first divergent step and writes a report (AC2)."""
    sdd_dir = tmp_path / ".sdd"
    journal = _make_journal(sdd_dir, "run-2")

    rows = journal.path.read_text().splitlines()
    tampered = json.loads(rows[2])
    tampered["task_id"] = "T-INJECTED"  # non-deterministic tool result at step 2
    rows[2] = json.dumps(tampered)
    journal.path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    result = CliRunner().invoke(replay_cmd, ["run-2", "--sdd-dir", str(sdd_dir), "--verify"])

    assert result.exit_code == 1
    assert "2" in result.output
    report = sdd_dir / "runs" / "run-2" / "divergence_report.json"
    assert report.exists()
    payload = json.loads(report.read_text())
    assert payload["step_index"] == 2
    assert payload["expected_hash"]
    assert payload["actual_hash"]


def test_from_step_reconstructs_identical_state(tmp_path: Path) -> None:
    """--from-step N reconstructs identical state for two invocations (AC4)."""
    sdd_dir = tmp_path / ".sdd"
    _make_journal(sdd_dir, "run-3")

    runner = CliRunner()
    first = runner.invoke(replay_cmd, ["run-3", "--sdd-dir", str(sdd_dir), "--from-step", "3", "--as-json"])
    second = runner.invoke(replay_cmd, ["run-3", "--sdd-dir", str(sdd_dir), "--from-step", "3", "--as-json"])

    assert first.exit_code == 0
    assert second.exit_code == 0
    assert first.output == second.output
    assert JOURNAL_FILENAME  # imported to pin the canonical filename
    payload = json.loads(first.output)
    assert payload["step_count"] == 3
    assert payload["head_hash"]


def _torn_journal(sdd_dir: Path, run_id: str) -> None:
    """Append a crash-torn fragment to an existing journal's final line."""
    journal = EventJournal(run_id=run_id, sdd_dir=sdd_dir)
    with journal.path.open("a", encoding="utf-8") as f:
        f.write('{"event": "run_completed", "run_id": "run-4", "prev_ha')


def test_repair_truncates_the_torn_tail_and_makes_resume_possible(tmp_path: Path) -> None:
    """``bernstein replay repair <RUN_ID>`` fixes the unresumable case (#3910)."""
    sdd_dir = tmp_path / ".sdd"
    journal = _make_journal(sdd_dir, "run-4")
    _torn_journal(sdd_dir, "run-4")
    with pytest.raises(ValueError, match=r"torn write"):
        EventJournal.resume("run-4", sdd_dir)

    result = CliRunner().invoke(replay_cmd, ["repair", "run-4", "--sdd-dir", str(sdd_dir)])

    assert result.exit_code == 0
    assert "Repaired" in result.output
    resumed = EventJournal.resume("run-4", sdd_dir)
    assert resumed.head() == journal.head()


def test_repair_noop_reports_clean_journal(tmp_path: Path) -> None:
    sdd_dir = tmp_path / ".sdd"
    _make_journal(sdd_dir, "run-5")

    result = CliRunner().invoke(replay_cmd, ["repair", "run-5", "--sdd-dir", str(sdd_dir)])

    assert result.exit_code == 0
    assert "Nothing to repair" in result.output


def test_repair_refuses_a_middle_discard_without_touching_the_file(tmp_path: Path) -> None:
    sdd_dir = tmp_path / ".sdd"
    _make_journal(sdd_dir, "run-6")
    journal = EventJournal("run-6", sdd_dir)
    lines = journal.path.read_text(encoding="utf-8").splitlines(keepends=True)
    lines.insert(2, "not json\n")
    journal.path.write_text("".join(lines), encoding="utf-8")
    poisoned = journal.path.read_bytes()

    result = CliRunner().invoke(replay_cmd, ["repair", "run-6", "--sdd-dir", str(sdd_dir)])

    assert result.exit_code == 2
    assert "Repair refused" in result.output
    assert "corruption" in result.output
    assert journal.path.read_bytes() == poisoned
