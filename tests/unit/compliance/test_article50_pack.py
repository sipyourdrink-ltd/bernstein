"""Window selection is tied to authenticated production entries, regardless of clock units."""

from datetime import date

import pytest

from bernstein.core.compliance.pack import _article50_candidates
from bernstein.core.lineage.spine import ARTIFACT_ATTEMPT_STEP_PREFIX, JOURNAL_SEAL_STEP_PREFIX, LineageSpine
from bernstein.core.security.audit import load_or_create_audit_key


def test_window_uses_last_matching_production_in_append_order(tmp_path, monkeypatch):
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    key = load_or_create_audit_key()
    lineage = tmp_path / "lineage"
    spine = LineageSpine(lineage, run_id="a", hmac_key=key)
    for name, step, timestamp, content in (
        ("a.txt", "first", 1780315200, b"first"),
        ("a.txt", "second", 1780315200000, b"last in window"),
        ("a.txt", "later", 1780444800000000000, b"outside"),
        ("b.txt", "microseconds", 1780315200000000, b"second artifact"),
        ("journal", JOURNAL_SEAL_STEP_PREFIX + "seal", 1780315200, b"journal"),
        ("declared", ARTIFACT_ATTEMPT_STEP_PREFIX + "task", 1780315200, b"task"),
    ):
        spine.record(artifact_path=name, content=content, actor="fixture", step_id=step, model="", timestamp=timestamp)
    second_run = LineageSpine(lineage, run_id="b", hmac_key=key)
    second_run.record(
        artifact_path="a.txt", content=b"other run", actor="fixture", step_id="write", model="", timestamp=1780315200
    )
    selected = _article50_candidates(lineage, date(2026, 6, 1), date(2026, 6, 2))
    assert set(selected) == {("a", "a.txt"), ("a", "b.txt"), ("b", "a.txt")}
    assert selected[("a", "a.txt")][0].step_id == "second"
    assert all(day == "2026-06-01" for _, day in selected.values())


def test_missing_inventory_is_distinct_from_empty(tmp_path):
    start = date(2026, 6, 1)
    with pytest.raises(ValueError, match="source_unavailable"):
        _article50_candidates(tmp_path / "missing", start, start)
    assert _article50_candidates(tmp_path, start, start) == {}


def test_incomplete_run_inventory_fails_closed(tmp_path):
    run = tmp_path / "incomplete"
    run.mkdir()
    (run / "spine.head").write_text("{}")
    with pytest.raises(ValueError, match="source_unavailable"):
        _article50_candidates(tmp_path, date(2026, 6, 1), date(2026, 6, 2))


def test_legacy_signed_head_anchors_a_mixed_scheme_log(tmp_path, monkeypatch):
    import hashlib
    import hmac
    import json

    from bernstein.core.lineage.spine import compute_entry_hash, content_hash_of

    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    key = load_or_create_audit_key()
    root = tmp_path / "lineage"
    spine = LineageSpine(root, run_id="mixed", hmac_key=key)
    spine.run_dir.mkdir(parents=True)

    def legacy_record(body):
        canonical = json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
        return json.dumps({**body, "hmac": hmac.new(key, canonical, hashlib.sha256).hexdigest()}).encode()

    fields = dict(
        prev_hash="",
        artifact_path="old.txt",
        content_hash=content_hash_of(b"old"),
        actor="fixture",
        step_id="write",
        model="",
        timestamp=1780315200,
    )
    digest = compute_entry_hash(**fields)
    spine.spine_path.write_bytes(legacy_record({**fields, "v": 1, "entry_hash": digest}) + b"\n")
    old_head = legacy_record({"count": 1, "head_hash": digest})
    spine.head_path.write_bytes(old_head)
    spine.record(
        artifact_path="new.txt", content=b"new", actor="fixture", step_id="write", model="", timestamp=1780315200
    )
    window = date(2026, 6, 1)
    assert set(_article50_candidates(root, window, window)) == {("mixed", "old.txt"), ("mixed", "new.txt")}
    spine.head_path.write_bytes(old_head)
    assert set(_article50_candidates(root, window, window)) == {("mixed", "old.txt"), ("mixed", "new.txt")}


def test_jcs_spine_head_accepts_its_verified_prefix(tmp_path, monkeypatch):
    from bernstein.core.lineage.spine import HASH_PROFILE_JCS_V2

    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    root = tmp_path / "lineage"
    spine = LineageSpine(root, run_id="jcs", hmac_key=load_or_create_audit_key(), hash_profile=HASH_PROFILE_JCS_V2)
    spine.record(
        artifact_path="first.txt", content=b"first", actor="fixture", step_id="write", model="", timestamp=1780315200
    )
    first_head = spine.head_path.read_bytes()
    spine.record(
        artifact_path="second.txt", content=b"second", actor="fixture", step_id="write", model="", timestamp=1780315200
    )
    spine.head_path.write_bytes(first_head)
    window = date(2026, 6, 1)
    assert set(_article50_candidates(root, window, window)) == {("jcs", "first.txt"), ("jcs", "second.txt")}
