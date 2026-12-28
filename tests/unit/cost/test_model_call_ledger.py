"""Unit tests for the per-invocation model-call ledger.

Cost accounting prices tokens (``bernstein.core.cost.model_prices``) but
carries no call identity: which capability called which adapter, with what
resolved parameters, what went in and what came back. These tests pin the
record that holds all of it, its content hash, the guarded status graph,
the opt-in identical-call short circuit, and the replay contract that
leaves the original record untouched.

Everything here runs against a real ``.sdd`` directory and a real JSONL
file: the ledger's whole job is durability, so an in-memory double would
prove nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bernstein.adapters.base import CLIAdapter
from bernstein.core.cost.model_call_ledger import (
    InvalidStatusTransitionError,
    ModelCallLedger,
    ModelCallRecord,
)
from bernstein.core.cost.model_prices import price_model_usage


def _ledger(tmp_path: Path) -> ModelCallLedger:
    return ModelCallLedger(sdd_dir=tmp_path / ".sdd")


class TestRecordIdentity:
    def test_one_record_per_invocation_carries_full_call_identity(self, tmp_path: Path) -> None:
        """Load-bearing: one record holds every field of a model call.

        On the pre-change tree no type combines capability id, adapter id,
        model identifier, resolved parameters, input and output, so an
        operator reading the cost ledger cannot reconstruct what a call
        actually sent or received.
        """
        ledger = _ledger(tmp_path)

        record = ledger.invoke(
            capability_id="review.summarise",
            adapter_id="claude",
            model="claude-opus-4",
            model_version="20260501",
            parameters={"temperature": 0.0, "max_tokens": 512},
            parameter_schema_version="claude/2",
            input_text="summarise this diff",
            journal_entry_id="entry-7",
            call=lambda: "the diff renames two helpers",
        )

        assert record.capability_id == "review.summarise"
        assert record.adapter_id == "claude"
        assert record.model == "claude-opus-4"
        assert record.model_version == "20260501"
        assert record.model_identifier == "claude-opus-4@20260501"
        assert record.parameters == {"temperature": 0.0, "max_tokens": 512}
        assert record.parameter_schema_version == "claude/2"
        assert record.input_text == "summarise this diff"
        assert record.output_text == "the diff renames two helpers"
        assert record.status == "succeeded"
        assert record.journal_entry_id == "entry-7"
        assert record.created_at > 0.0
        assert record.started_at >= record.created_at
        assert record.finished_at >= record.started_at

        # An invocation has one logical ID throughout its durable lifecycle.
        stored = ledger.list_records()
        assert len(stored) == 1
        assert stored[0] == record

        rows = [
            json.loads(line)
            for line in (tmp_path / ".sdd" / "runtime" / "model_calls.jsonl").read_text().splitlines()
            if line.strip()
        ]
        assert [(row["kind"], row["record"]["id"], row["record"]["status"]) for row in rows] == [
            ("model_call", record.id, "running"),
            ("model_call", record.id, "succeeded"),
        ]
        assert rows[-1]["record"]["output_text"] == record.output_text

    def test_content_hash_is_stable_for_identical_inputs(self) -> None:
        """The hash covers call identity only, independent of key order."""
        first = ModelCallRecord.new(
            capability_id="x",
            adapter_id="claude",
            model="claude-opus-4",
            parameters={"temperature": 0.0, "top_p": 1.0},
            input_text="hello",
        )
        second = ModelCallRecord.new(
            capability_id="x",
            adapter_id="claude",
            model="claude-opus-4",
            parameters={"top_p": 1.0, "temperature": 0.0},
            input_text="hello",
        )

        assert first.id != second.id
        assert first.content_hash() == second.content_hash()

        # Any of the four identity fields changing changes the hash.
        assert (
            ModelCallRecord.new(
                capability_id="y",
                adapter_id="claude",
                model="claude-opus-4",
                parameters={"temperature": 0.0, "top_p": 1.0},
                input_text="hello",
            ).content_hash()
            != first.content_hash()
        )
        assert (
            ModelCallRecord.new(
                capability_id="x",
                adapter_id="claude",
                model="claude-opus-4",
                parameters={"temperature": 0.0, "top_p": 1.0},
                input_text="goodbye",
            ).content_hash()
            != first.content_hash()
        )


class TestReuseIdentical:
    def test_reuse_identical_short_circuits_and_marks_reused(self, tmp_path: Path) -> None:
        ledger = _ledger(tmp_path)
        calls: list[str] = []

        def _call() -> str:
            calls.append("called")
            return "answer"

        first = ledger.invoke(
            capability_id="x",
            adapter_id="claude",
            model="claude-opus-4",
            parameters={"temperature": 0.0},
            input_text="question",
            call=_call,
            reuse_identical=True,
        )
        second = ledger.invoke(
            capability_id="x",
            adapter_id="claude",
            model="claude-opus-4",
            parameters={"temperature": 0.0},
            input_text="question",
            call=_call,
            reuse_identical=True,
        )

        assert calls == ["called"]
        assert first.reused is False
        assert second.reused is True
        assert second.reused_from == first.id
        assert second.output_text == first.output_text
        assert second.content_hash() == first.content_hash()
        assert len(ledger.list_records()) == 2

    def test_reuse_identical_default_off_always_calls_adapter(self, tmp_path: Path) -> None:
        ledger = _ledger(tmp_path)
        calls: list[str] = []

        def _call() -> str:
            calls.append("called")
            return "answer"

        for _ in range(2):
            record = ledger.invoke(
                capability_id="x",
                adapter_id="claude",
                model="claude-opus-4",
                parameters={"temperature": 0.0},
                input_text="question",
                call=_call,
            )
            assert record.reused is False
            assert record.reused_from == ""

        assert calls == ["called", "called"]


class TestStatusTransitions:
    def test_invalid_status_transition_raises_and_is_journaled(self, tmp_path: Path) -> None:
        ledger = _ledger(tmp_path)
        record = ModelCallRecord.new(
            capability_id="x",
            adapter_id="claude",
            model="claude-opus-4",
            parameters={},
            input_text="question",
        )

        # pending -> succeeded skips running and is refused.
        with pytest.raises(InvalidStatusTransitionError):
            ledger.transition(record, "succeeded")

        running = ledger.transition(record, "running")
        succeeded = ledger.transition(running, "succeeded")

        # A terminal status has no outgoing edge.
        with pytest.raises(InvalidStatusTransitionError):
            ledger.transition(succeeded, "running")

        refusals = ledger.refusals()
        assert [(r.from_status, r.to_status) for r in refusals] == [
            ("pending", "succeeded"),
            ("succeeded", "running"),
        ]
        assert all(r.record_id == record.id for r in refusals)

    def test_refusal_is_journaled_to_the_same_durable_file(self, tmp_path: Path) -> None:
        ledger = _ledger(tmp_path)
        record = ModelCallRecord.new(
            capability_id="x",
            adapter_id="claude",
            model="claude-opus-4",
            parameters={},
            input_text="question",
        )
        with pytest.raises(InvalidStatusTransitionError):
            ledger.transition(record, "failed")

        reopened = _ledger(tmp_path)
        assert len(reopened.refusals()) == 1
        assert reopened.list_records() == []


class TestReplay:
    def test_replay_writes_new_record_linked_to_original_which_stays_immutable(self, tmp_path: Path) -> None:
        ledger = _ledger(tmp_path)
        outputs = iter(["first answer", "second answer"])

        original = ledger.invoke(
            capability_id="x",
            adapter_id="claude",
            model="claude-opus-4",
            parameters={"temperature": 0.0},
            input_text="question",
            call=lambda: next(outputs),
        )

        replayed = ledger.replay(original.id, call=lambda: next(outputs))
        assert replayed is not None
        assert replayed.id != original.id
        assert replayed.replay_of == original.id
        # The stored parameters are re-executed verbatim.
        assert replayed.capability_id == original.capability_id
        assert replayed.parameters == original.parameters
        assert replayed.input_text == original.input_text
        assert replayed.content_hash() == original.content_hash()
        assert replayed.output_text == "second answer"

        # The original is untouched on disk, not rebuilt in place.
        reopened = _ledger(tmp_path)
        stored_original = reopened.get_record(original.id)
        assert stored_original == original
        assert stored_original is not None
        assert stored_original.output_text == "first answer"
        assert stored_original.replay_of == ""
        assert len(reopened.list_records()) == 2
        assert reopened.replays_of(original.id) == [replayed.id]

    def test_replay_of_unknown_record_returns_none(self, tmp_path: Path) -> None:
        ledger = _ledger(tmp_path)
        assert ledger.replay("nope", call=lambda: "x") is None


class TestCostJoin:
    def test_cost_row_carries_model_call_id(self, tmp_path: Path) -> None:
        ledger = _ledger(tmp_path)
        record = ledger.invoke(
            capability_id="x",
            adapter_id="claude",
            model="gpt-5-mini",
            parameters={},
            input_text="question",
            call=lambda: "answer",
        )

        priced = price_model_usage(
            "gpt-5-mini",
            input_tokens=1_000,
            output_tokens=100,
            model_call_id=record.id,
        )
        assert priced.model_call_id == record.id
        assert ledger.get_record(priced.model_call_id) == record

    def test_cost_row_model_call_id_defaults_to_empty(self) -> None:
        priced = price_model_usage("gpt-5-mini", input_tokens=1_000, output_tokens=100)
        assert priced.model_call_id == ""


def test_stale_finish_snapshot_cannot_overwrite_terminal_call(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    running = ledger.begin_call(capability_id="test", adapter_id="fake", model="fake")
    first = ledger.finish_call(running, output_text="original output")
    with pytest.raises(InvalidStatusTransitionError):
        ledger.finish_call(running, error="late callback")
    assert _ledger(tmp_path).get_record(running.id) == first


def test_separate_cached_ledgers_preserve_first_terminal_result(tmp_path: Path) -> None:
    first = _ledger(tmp_path)
    running = first.begin_call(capability_id="test", adapter_id="fake", model="fake")
    second = _ledger(tmp_path)
    assert second.get_record(running.id) == running
    terminal = first.finalize_call(running.id, output_text="first result")
    assert second.finalize_call(running.id, error="late callback") == terminal
    assert _ledger(tmp_path).get_record(running.id) == terminal


def test_concurrent_finalizers_commit_only_one_terminal_row(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    running = _ledger(tmp_path).begin_call(capability_id="test", adapter_id="fake", model="fake")
    barrier = Barrier(2)

    def finalize(output: str):
        ledger = _ledger(tmp_path)
        assert ledger.get_record(running.id) == running
        barrier.wait(timeout=5)
        return ledger.finalize_call(running.id, output_text=output)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(finalize, output) for output in ("one", "two")]
        results = [future.result(timeout=10) for future in futures]
    assert results[0] == results[1]
    rows = [json.loads(line) for line in _ledger(tmp_path).path.read_text().splitlines()]
    terminal_rows = [r for r in rows if r.get("record", {}).get("status") == "succeeded"]
    assert len(terminal_rows) == 1


class _SpawnOnlyFixture(CLIAdapter):
    def name(self) -> str:
        return "Fixture display"

    def spawn(self, **kwargs):
        raise AssertionError("the fixture must never launch a worker")


class _DirectFixture(_SpawnOnlyFixture):
    provides = ("fixture-canonical",)
    model_version = "model-3"
    parameter_schema_version = "schema-2"

    def __init__(self, output: str = "first") -> None:
        self.calls = 0
        self.output = output

    def invoke(self, **kwargs) -> str:
        self.calls += 1
        return self.output


def _direct(ledger, adapter, **kwargs):
    return ledger.invoke_adapter(
        adapter=adapter, capability_id="summarize", model="local", input_text="fixture", **kwargs
    )


@pytest.fixture
def registered_direct(monkeypatch: pytest.MonkeyPatch):
    from bernstein.adapters.registry import _ADAPTERS

    adapter = _DirectFixture()
    for key in ("fixture-alias", "fixture-canonical"):
        monkeypatch.setitem(_ADAPTERS, key, adapter)
    return adapter


@pytest.mark.parametrize("via_adapter", [True, False])
def test_inherited_direct_method_is_refused_before_cache_or_admission(tmp_path: Path, via_adapter: bool) -> None:
    ledger = _ledger(tmp_path)
    adapter = _SpawnOnlyFixture()
    with pytest.raises(NotImplementedError, match="direct"):
        if via_adapter:
            adapter.invoke_recorded(
                ledger=ledger, capability_id="summarize", model="local", input_text="fixture", reuse_identical=True
            )
        else:
            _direct(ledger, adapter, reuse_identical=True)
    assert ledger.list_records() == []
    assert not ledger.path.exists()


@pytest.mark.parametrize(
    "override",
    [
        {"adapter_id": "wrong-adapter"},
        {"model_version": "old-model"},
        {"model_version": ""},
        {"parameter_schema_version": "old-schema"},
        {"parameter_schema_version": ""},
    ],
)
def test_explicit_metadata_assertions_fail_before_call(tmp_path: Path, registered_direct, override) -> None:
    ledger = _ledger(tmp_path)
    with pytest.raises(ValueError):
        _direct(ledger, registered_direct, **override)
    assert registered_direct.calls == 0
    assert ledger.list_records() == []


def test_registered_alias_and_display_label_round_trip_through_cli(tmp_path: Path, registered_direct) -> None:
    from click.testing import CliRunner

    from bernstein.adapters.registry import get_adapter
    from bernstein.cli.commands.cost import cost_cmd

    ledger = _ledger(tmp_path)
    by_alias = get_adapter("fixture-alias")
    original = by_alias.invoke_recorded(ledger=ledger, capability_id="summarize", model="local", input_text="fixture")
    assert original.adapter_id == "fixture-canonical"
    assert original.invocation_kind == "direct"
    second = _direct(
        ledger,
        by_alias,
        adapter_id="fixture-alias",
        model_version="model-3",
        parameter_schema_version="schema-2",
        reuse_identical=True,
    )
    assert second.reused_from == original.id
    result = CliRunner().invoke(
        cost_cmd, ["model-call", "replay", "--sdd-dir", str(tmp_path / ".sdd"), "--record-id", original.id]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["replay_of"] == original.id
    assert registered_direct.calls == 2


def test_different_registered_instances_with_same_display_and_versions_cannot_replay_or_reuse(
    tmp_path: Path, registered_direct, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bernstein.adapters.registry import _ADAPTERS

    alternate = _DirectFixture("second")
    monkeypatch.setitem(_ADAPTERS, "fixture-alternate", alternate)
    monkeypatch.setitem(_ADAPTERS, "fixture-default", _DirectFixture)
    ledger = _ledger(tmp_path)
    original = _direct(ledger, registered_direct)
    with pytest.raises(ValueError, match="adapter"):
        ledger.replay_adapter(original.id, adapter=alternate)
    assert alternate.calls == 0
    second = _direct(ledger, alternate, reuse_identical=True)
    assert second.output_text == "second" and not second.reused
    assert second.adapter_id == "fixture-alternate" and alternate.calls == 1
    assert ledger.replays_of(original.id) == []


@pytest.mark.parametrize("origin", ["spawn", "callback", "legacy"])
def test_direct_exact_replay_refuses_other_or_unknown_operations(
    tmp_path: Path, registered_direct, origin: str
) -> None:
    from bernstein.core.cost.model_call_ledger import begin_adapter_call

    ledger = _ledger(tmp_path)
    if origin == "spawn":
        started = begin_adapter_call(
            tmp_path / ".sdd",
            adapter=registered_direct,
            capability_id="summarize",
            adapter_id="fixture-canonical",
            model="local",
            input_text="fixture",
        )
        original = ledger.finalize_call(started.id, output_text="worker output")
    elif origin == "callback":
        original = ledger.invoke(
            capability_id="summarize",
            adapter_id="fixture-canonical",
            model="local",
            model_version="model-3",
            parameter_schema_version="schema-2",
            input_text="fixture",
            call=lambda: "callback output",
        )
    else:
        original = _direct(ledger, registered_direct)
        old = original.to_dict()
        old.pop("invocation_kind", None)
        old.pop("adapter_binding", None)
        old["schema_version"] = 1
        ledger.path.write_text(json.dumps({"kind": "model_call", "record": old}) + "\n")
    ledger = _ledger(tmp_path)
    visible = ledger.get_record(original.id)
    assert visible is not None and visible.output_text == original.output_text
    calls = registered_direct.calls
    with pytest.raises(ValueError, match="replay"):
        ledger.replay_adapter(original.id, adapter=registered_direct)
    assert registered_direct.calls == calls
    fresh = _direct(ledger, registered_direct, reuse_identical=True)
    assert not fresh.reused and registered_direct.calls == calls + 1
    assert ledger.replays_of(original.id) == []


def test_long_lived_read_and_reuse_observe_external_completion(tmp_path: Path) -> None:
    reader, writer = _ledger(tmp_path), _ledger(tmp_path)
    assert reader.list_records() == []
    call = writer.begin_call(capability_id="c", adapter_id="a", model="m")
    assert reader.get_record(call.id) == call
    terminal = writer.finalize_call(call.id, output_text="completed elsewhere")
    assert reader.get_record(call.id) == terminal
    assert reader.find_reusable(terminal.content_hash()) == terminal
    first = writer.invoke(capability_id="lookup", adapter_id="a", model="m", call=lambda: "answer")
    second = reader.invoke(
        capability_id="lookup",
        adapter_id="a",
        model="m",
        reuse_identical=True,
        call=lambda: pytest.fail("duplicate call"),
    )
    assert second.reused_from == first.id
    writer.replay(first.id, call=lambda: "replay")
    assert len(reader.replays_of(first.id)) == 1


def test_refresh_decodes_only_appended_rows_then_rebuilds_replaced_history(tmp_path: Path) -> None:
    from unittest.mock import patch

    reader, writer = _ledger(tmp_path), _ledger(tmp_path)
    for number in range(8):
        writer.invoke(
            capability_id="fixture", adapter_id="fixture", model="m", input_text=str(number), call=lambda: "ok"
        )
    with patch.object(ModelCallRecord, "from_dict", wraps=ModelCallRecord.from_dict) as decode:
        assert len(reader.list_records()) == 8
        assert decode.call_count == 16
        assert len(reader.list_records()) == 8
        assert decode.call_count == 16
        running = writer.begin_call(capability_id="fixture", adapter_id="fixture", model="m")
        assert reader.get_record(running.id) == running
        assert decode.call_count == 17
        writer.finalize_call(running.id, output_text="done")
        assert reader.get_record(running.id).output_text == "done"
        assert decode.call_count == 18
    old_rows = reader.path.read_bytes().splitlines(keepends=True)
    replacement = reader.path.with_suffix(".restored")
    replacement.write_bytes(b"".join(old_rows[:2]))
    replacement.replace(reader.path)
    assert len(reader.list_records()) == 1
    assert reader.get_record(running.id) is None


def test_unregistered_adapters_with_equal_labels_do_not_share_exact_replay(tmp_path: Path) -> None:
    class Alternate(_DirectFixture):
        pass

    ledger = _ledger(tmp_path)
    admitted = _DirectFixture()
    first = _direct(ledger, admitted)
    second_instance = _DirectFixture("second instance")
    with pytest.raises(ValueError, match="adapter"):
        ledger.replay_adapter(first.id, adapter=second_instance)
    assert second_instance.calls == 0
    assert _direct(ledger, second_instance, reuse_identical=True).output_text == "second instance"
    with pytest.raises(ValueError, match="adapter"):
        _ledger(tmp_path).replay_adapter(first.id, adapter=admitted)
    assert _direct(ledger, admitted, reuse_identical=True).reused_from == first.id
    other = Alternate("alternate")
    with pytest.raises(ValueError, match="adapter"):
        ledger.replay_adapter(first.id, adapter=other)
    assert other.calls == 0
    assert _direct(ledger, other, reuse_identical=True).output_text == "alternate"


def test_manual_callback_replay_cannot_relabel_a_direct_call(tmp_path: Path, registered_direct) -> None:
    ledger = _ledger(tmp_path)
    first = _direct(ledger, registered_direct)
    with pytest.raises(ValueError, match="callback"):
        ledger.replay(first.id, call=lambda: pytest.fail("unexpected direct replay through callback"))
    assert ledger.replays_of(first.id) == []


def test_registered_caching_wrapper_and_its_inner_use_the_same_canonical_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bernstein.adapters.caching_adapter import CachingAdapter
    from bernstein.adapters.registry import _ADAPTERS, get_adapter

    inner = _DirectFixture()
    wrapped = CachingAdapter(inner, tmp_path)
    monkeypatch.setitem(_ADAPTERS, "fixture-wrapped", wrapped)
    ledger = _ledger(tmp_path)
    original = _direct(ledger, get_adapter("fixture-wrapped"), adapter_id="fixture-wrapped")
    assert original.adapter_id == "fixture-wrapped"
    replay = ledger.replay_adapter(original.id, adapter=inner)
    assert replay is not None and replay.replay_of == original.id
    assert inner.calls == 2


@pytest.mark.parametrize("option", ["--model-version", "--parameter-schema-version"])
def test_cli_version_flags_assert_even_an_explicit_empty_version(
    tmp_path: Path, registered_direct, option: str
) -> None:
    from click.testing import CliRunner

    from bernstein.cli.commands.cost import cost_cmd

    result = CliRunner().invoke(
        cost_cmd,
        [
            "model-call",
            "invoke",
            "--sdd-dir",
            str(tmp_path / ".sdd"),
            "--capability-id",
            "fixture",
            "--adapter-id",
            "fixture-alias",
            "--model",
            "local",
            "--input",
            "fixture",
            option,
            "",
        ],
    )
    assert result.exit_code == 1 and "version" in result.output
    assert registered_direct.calls == 0 and not _ledger(tmp_path).path.exists()


_PUBLIC_DIGEST_REQUEST = {
    "capability_id": "agent.backend",
    "model": "local-fixture",
    "input_text": "compare ordinary fixture",
}
_PUBLIC_DIGEST = "3aa72804b2fad8aaacdd4d3486b4dd28500523b4719498774a226664edd77ddd"


def test_public_digest_is_the_historical_request_hash_across_registered_adapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bernstein.adapters.registry import _ADAPTERS

    ledger = _ledger(tmp_path)
    for number in range(2):
        key = f"digest-adapter-{number}"
        adapter = _DirectFixture()
        adapter.model_version = "20261101"
        adapter.parameter_schema_version = f"schema-{number}"
        monkeypatch.setitem(_ADAPTERS, key, adapter)
        record = ledger.invoke_adapter(adapter=adapter, adapter_id=key, **_PUBLIC_DIGEST_REQUEST)
        assert record.adapter_id == key and record.model_identifier == "local-fixture@20261101"
        assert record.content_hash() == _PUBLIC_DIGEST
        assert _ledger(tmp_path).get_record(record.id).to_dict()["content_hash"] == _PUBLIC_DIGEST


def test_public_digest_survives_fresh_unregistered_bindings_and_callback_kind(tmp_path: Path) -> None:
    adapter = _DirectFixture()
    adapter.model_version = "20261101"
    first = _ledger(tmp_path).invoke_adapter(adapter=adapter, **_PUBLIC_DIGEST_REQUEST)
    second = _ledger(tmp_path).invoke_adapter(adapter=adapter, reuse_identical=True, **_PUBLIC_DIGEST_REQUEST)
    callback = _ledger(tmp_path).invoke(
        adapter_id="fixture", model_version="20261101", call=lambda: "callback", **_PUBLIC_DIGEST_REQUEST
    )
    assert first.adapter_binding != second.adapter_binding and not second.reused
    assert adapter.calls == 2 and callback.invocation_kind == "callback"
    assert [item.content_hash() for item in (first, second, callback)] == [_PUBLIC_DIGEST] * 3


def test_legacy_nonzero_token_digest_encoding_is_preserved() -> None:
    from dataclasses import replace

    record = ModelCallRecord.new(
        adapter_id="fixture",
        model_version="20261101",
        prompt_tokens=8,
        completion_tokens=3,
        **_PUBLIC_DIGEST_REQUEST,
    )
    golden = "dd429e15cf2cea95eea3c9de749eb2121bd9ddd301c17f98f7607c9377590706"
    assert replace(record, schema_version=1).content_hash() == golden
    assert record.to_dict()["content_hash"] == golden


def test_reuse_skips_newer_incompatible_success_and_selects_earlier_adapter(
    tmp_path: Path, registered_direct, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bernstein.adapters.registry import _ADAPTERS

    ledger = _ledger(tmp_path)
    other = _DirectFixture("other output")
    monkeypatch.setitem(_ADAPTERS, "other-digest-provider", other)
    first = _direct(ledger, registered_direct)
    latest = _direct(ledger, other)
    again = _direct(ledger, registered_direct, reuse_identical=True)
    assert again.reused_from == first.id and again.output_text == first.output_text
    assert again.reused_from != latest.id and registered_direct.calls == other.calls == 1


@pytest.mark.parametrize(
    ("first_model", "second_model", "first_version", "second_version", "first_schema", "second_schema"),
    [
        ("local@v", "local", "", "v", "schema", "schema"),
        ("local", "local", "v", "v", "schema-1", "schema-2"),
    ],
)
def test_equal_displayed_model_identifier_and_digest_still_require_compatible_reuse(
    tmp_path: Path,
    first_model: str,
    second_model: str,
    first_version: str,
    second_version: str,
    first_schema: str,
    second_schema: str,
) -> None:
    ledger = _ledger(tmp_path)
    options = {"capability_id": "fixture", "adapter_id": "fixture", "input_text": "same"}
    first = ledger.invoke(
        model=first_model,
        model_version=first_version,
        parameter_schema_version=first_schema,
        call=lambda: "first",
        **options,
    )
    second = ledger.invoke(
        model=second_model,
        model_version=second_version,
        parameter_schema_version=second_schema,
        reuse_identical=True,
        call=lambda: "second",
        **options,
    )
    assert first.model_identifier == second.model_identifier
    assert not second.reused and second.output_text == "second"
    assert first.content_hash() == second.content_hash()
