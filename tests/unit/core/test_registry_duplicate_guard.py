"""Regression tests for the shared registry duplicate-id guard (issue #5104).

``bernstein.core.registry_guard.DuplicateGuard`` is the one duplicate-check
helper that registry classes under ``src/bernstein`` compose into their
``register`` method, instead of each reinventing (or, as with
``AgentRegistry.register_definition``, promising in its docstring and then
skipping) the check. This slice migrates ``AgentRegistry`` only; the guard
itself is exercised directly, and through that one registry via a fixture
package that fails to import when it registers the same id twice.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
from bernstein.core.models import ModelConfig

from bernstein.agents.registry import AgentDefinition, AgentRegistry
from bernstein.core.registry_guard import DuplicateGuard, DuplicateRegistrationError, load_decision_journal

_FIXTURE_PACKAGE = "tests.fixtures.duplicate_registry_package"


def _unload_fixture_package() -> None:
    """Drop the fixture package (and its submodules) from ``sys.modules``.

    Each test that imports it needs a fresh run of its module-level
    registration code, and a module that failed to import mid-way can leave
    a partial entry in ``sys.modules`` that would otherwise short-circuit
    the next import.
    """
    for name in list(sys.modules):
        if name == _FIXTURE_PACKAGE or name.startswith(_FIXTURE_PACKAGE + "."):
            del sys.modules[name]


@pytest.fixture(autouse=True)
def _isolate_fixture_package() -> None:
    _unload_fixture_package()
    yield
    _unload_fixture_package()


def _make_definition(name: str, role: str = "role") -> AgentDefinition:
    return AgentDefinition(
        name=name,
        role=role,
        model_config=ModelConfig(model="sonnet", effort="normal"),
        version="1.0.0",
    )


# --- DuplicateGuard, exercised directly ---


class TestDuplicateGuard:
    def test_first_registration_succeeds(self) -> None:
        guard = DuplicateGuard("widgets")
        guard.register("a", "pkg.mod_a")  # must not raise
        assert guard.module_path_for("a") == "pkg.mod_a"

    def test_second_registration_of_same_key_raises(self) -> None:
        guard = DuplicateGuard("widgets")
        guard.register("a", "pkg.mod_a")
        with pytest.raises(DuplicateRegistrationError):
            guard.register("a", "pkg.mod_b")

    def test_duplicate_error_names_both_module_paths(self) -> None:
        guard = DuplicateGuard("widgets")
        guard.register("a", "pkg.mod_a")
        with pytest.raises(DuplicateRegistrationError) as excinfo:
            guard.register("a", "pkg.mod_b")
        message = str(excinfo.value)
        assert "pkg.mod_a" in message
        assert "pkg.mod_b" in message

    def test_duplicate_registration_error_is_a_value_error(self) -> None:
        """Callers that already ``except ValueError`` keep working unchanged."""
        assert issubclass(DuplicateRegistrationError, ValueError)

    def test_custom_error_type_is_honored(self) -> None:
        class _CustomError(ValueError):
            pass

        guard = DuplicateGuard("widgets")
        guard.register("a", "pkg.mod_a")
        with pytest.raises(_CustomError):
            guard.register("a", "pkg.mod_b", error_type=_CustomError)

    def test_forget_allows_re_registration(self) -> None:
        guard = DuplicateGuard("widgets")
        guard.register("a", "pkg.mod_a")
        guard.forget("a")
        guard.register("a", "pkg.mod_b")  # must not raise
        assert guard.module_path_for("a") == "pkg.mod_b"

    def test_different_keys_do_not_collide(self) -> None:
        guard = DuplicateGuard("widgets")
        guard.register("a", "pkg.mod_a")
        guard.register("b", "pkg.mod_b")  # must not raise
        assert guard.module_path_for("b") == "pkg.mod_b"


# --- The exact promise-vs-behavior gap named in the issue ---


class TestAgentRegistryDuplicateGuard:
    def test_agent_registry_raises_not_warns_on_duplicate_definition(self) -> None:
        """``register_definition`` must do what its own docstring promises.

        On main this logs a warning and silently overwrites; it must raise
        instead, matching the ``Raises: ValueError`` in its docstring
        (``DuplicateRegistrationError`` is a ``ValueError`` subclass).
        """
        registry = AgentRegistry()
        registry.register_definition(_make_definition("dup-agent", role="first"))

        with pytest.raises(ValueError, match="dup-agent"):
            registry.register_definition(_make_definition("dup-agent", role="second"))

        # The first registration must survive untouched -- no silent overwrite.
        assert registry.get_definition("dup-agent").role == "first"  # type: ignore[union-attr]

    def test_distinct_names_register_independently(self) -> None:
        registry = AgentRegistry()
        registry.register_definition(_make_definition("agent-one"))
        registry.register_definition(_make_definition("agent-two"))  # must not raise
        assert registry.get_definition("agent-two") is not None

    def test_unregister_then_reregister_is_allowed(self) -> None:
        registry = AgentRegistry()
        registry.register_definition(_make_definition("temp-agent"))
        registry.unregister_definition("temp-agent")
        registry.register_definition(_make_definition("temp-agent"))  # must not raise
        assert registry.get_definition("temp-agent") is not None


# --- Load-bearing: a fixture package that double-registers fails to import ---


def test_duplicate_id_registration_raises_at_import() -> None:
    """A package registering one id twice from two modules fails to import.

    Fails on main today: ``AgentRegistry.register_definition`` warns and
    overwrites instead of raising, so importing the fixture package
    succeeds when it must not.
    """
    with pytest.raises(DuplicateRegistrationError) as excinfo:
        importlib.import_module(_FIXTURE_PACKAGE)

    message = str(excinfo.value)
    assert f"{_FIXTURE_PACKAGE}.first" in message
    assert f"{_FIXTURE_PACKAGE}.second" in message


# --- Slices migrated under issue #5104 ---


def _dummy_tracker_factory(**kwargs: Any) -> Any:
    return None


class TestTrackersRegistryDuplicateGuard:
    def test_tracker_registry_duplicate_raises_duplicate_tracker_error(self) -> None:
        from bernstein.core.trackers.registry import DuplicateTrackerError, TrackerRegistry

        registry = TrackerRegistry()
        registry.register("test-tracker", _dummy_tracker_factory)

        with pytest.raises(DuplicateTrackerError) as excinfo:
            registry.register("test-tracker", _dummy_tracker_factory)

        assert "test-tracker" in str(excinfo.value)
        assert __name__ in str(excinfo.value)

    def test_tracker_registry_overwrite_allows_reregistration(self) -> None:
        from bernstein.core.trackers.registry import TrackerRegistry

        registry = TrackerRegistry()
        registry.register("test-tracker", _dummy_tracker_factory, summary="first")
        registry.register("test-tracker", _dummy_tracker_factory, summary="second", overwrite=True)
        assert registry.get("test-tracker").summary == "second"

    def test_tracker_registry_unregister_allows_reregistration(self) -> None:
        from bernstein.core.trackers.registry import TrackerRegistry

        registry = TrackerRegistry()
        registry.register("test-tracker", _dummy_tracker_factory)
        registry.unregister("test-tracker")
        registry.register("test-tracker", _dummy_tracker_factory)  # must not raise
        assert registry.get("test-tracker") is not None


class TestSandboxRegistryDuplicateGuard:
    def test_sandbox_registry_duplicate_raises(self) -> None:
        from bernstein.core.sandbox.registry import _Registry

        registry = _Registry()
        dummy_backend = object()  # type: ignore[arg-type]
        registry.register("test-sandbox", dummy_backend)

        with pytest.raises(DuplicateRegistrationError) as excinfo:
            registry.register("test-sandbox", dummy_backend)

        assert "Duplicate sandbox backend" in str(excinfo.value)
        assert "test-sandbox" in str(excinfo.value)

    def test_sandbox_registry_unregister_allows_reregistration(self) -> None:
        from bernstein.core.sandbox.registry import _Registry

        registry = _Registry()
        dummy_backend = object()  # type: ignore[arg-type]
        registry.register("test-sandbox", dummy_backend)
        registry.unregister("test-sandbox")
        registry.register("test-sandbox", dummy_backend)  # must not raise


class TestStorageRegistryDuplicateGuard:
    def test_storage_registry_duplicate_raises(self) -> None:
        from bernstein.core.storage.registry import _Registry

        registry = _Registry()
        dummy_sink = object()  # type: ignore[arg-type]
        registry.register("test-sink", dummy_sink)

        with pytest.raises(DuplicateRegistrationError) as excinfo:
            registry.register("test-sink", dummy_sink)

        assert "Duplicate artifact sink" in str(excinfo.value)
        assert "test-sink" in str(excinfo.value)

    def test_storage_registry_unregister_allows_reregistration(self) -> None:
        from bernstein.core.storage.registry import _Registry

        registry = _Registry()
        dummy_sink = object()  # type: ignore[arg-type]
        registry.register("test-sink", dummy_sink)
        registry.unregister("test-sink")
        registry.register("test-sink", dummy_sink)  # must not raise


# --- Review follow-ups: name normalisation, builtin and entrypoint guards ---


class _FakeEntryPoint:
    def __init__(self, name: str) -> None:
        self.name = name
        self.value = "fake.module:Thing"
        self.loaded = False

    def load(self) -> Any:
        self.loaded = True
        return object()


class TestUnregisterNormalisesName:
    def test_sandbox_unregister_normalises_name_like_register(self) -> None:
        from bernstein.core.sandbox.registry import _Registry

        registry = _Registry()
        backend = object()
        registry.register("  Test-Sandbox ", backend)  # stored as "Test-Sandbox"
        registry.unregister("  Test-Sandbox ")
        registry.register("Test-Sandbox", backend)  # stale guard entry must not block
        assert registry.get("Test-Sandbox") is backend

    def test_storage_unregister_normalises_name_like_register(self) -> None:
        from bernstein.core.storage.registry import _Registry

        registry = _Registry()
        sink = object()
        registry.register("  Test-Sink ", sink)
        registry.unregister("  Test-Sink ")
        registry.register("Test-Sink", sink)
        assert registry.get("Test-Sink") is sink


class TestBuiltinAndEntrypointGuards:
    def test_sandbox_builtin_refuses_overwrite(self) -> None:
        from bernstein.core.sandbox.registry import _Registry

        registry = _Registry()
        registry._load_builtins()
        with pytest.raises(DuplicateRegistrationError, match="worktree"):
            registry.register("worktree", object())

    def test_storage_builtin_refuses_overwrite(self) -> None:
        from bernstein.core.storage.registry import _Registry

        registry = _Registry()
        registry._load_builtins()
        with pytest.raises(DuplicateRegistrationError, match="local_fs"):
            registry.register("local_fs", object())

    def test_sandbox_entrypoint_skipped_when_already_registered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bernstein.core.sandbox import registry as mod

        registry = mod._Registry()
        original = object()
        registry.register("ext", original)
        ep = _FakeEntryPoint("ext")
        monkeypatch.setattr(mod, "entry_points", lambda group: [ep])
        registry._load_entrypoints()  # must not raise
        assert ep.loaded is False
        assert registry.get("ext") is original

    def test_storage_entrypoint_skipped_when_already_registered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bernstein.core.storage import registry as mod

        registry = mod._Registry()
        original = object()
        registry.register("ext", original)
        ep = _FakeEntryPoint("ext")
        monkeypatch.setattr(mod, "entry_points", lambda group: [ep])
        registry._load_entrypoints()  # must not raise
        assert ep.loaded is False
        assert registry.get("ext") is original


def test_tracker_duplicate_error_keeps_overwrite_hint() -> None:
    from bernstein.core.trackers.registry import DuplicateTrackerError, TrackerRegistry

    registry = TrackerRegistry()
    registry.register("hint-tracker", _dummy_tracker_factory)
    with pytest.raises(DuplicateTrackerError, match=r"overwrite=True"):
        registry.register("hint-tracker", _dummy_tracker_factory)


# --- Content hashes, supersession tombstones, decision journal, and new migrations ---


def _impl_alpha() -> str:
    return "alpha"


def _impl_beta() -> str:
    return "beta"


def test_duplicate_guard_records_content_hash_and_distinguishes_implementations() -> None:
    guard = DuplicateGuard("widgets")
    entry_a = guard.register("alpha", "pkg.alpha", implementation=_impl_alpha)
    entry_b = guard.register("beta", "pkg.beta", implementation=_impl_beta)

    assert entry_a.module_path == "pkg.alpha"
    assert entry_a.content_hash.startswith("sha256:")
    assert entry_b.content_hash.startswith("sha256:")
    assert entry_a.content_hash != entry_b.content_hash
    assert guard.content_hash_for("alpha") == entry_a.content_hash
    assert guard.entry_for("beta") == entry_b

    with pytest.raises(DuplicateRegistrationError) as excinfo:
        guard.register("alpha", "pkg.other", implementation=_impl_beta)
    assert entry_a.content_hash in str(excinfo.value)


def test_superseded_registration_raises_on_import_naming_canonical_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bernstein.core.registry_guard import SupersededRegistrationError

    pkg = tmp_path / "retired_fixture_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "legacy_impl.py").write_text(
        "from bernstein.core.registry_guard import mark_superseded_module\n"
        'mark_superseded_module(__name__, "bernstein.canonical.widget_v2")\n',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    with pytest.raises(SupersededRegistrationError) as excinfo:
        importlib.import_module("retired_fixture_pkg.legacy_impl")

    assert isinstance(excinfo.value, ImportError)
    assert "retired_fixture_pkg.legacy_impl" in str(excinfo.value)
    assert "bernstein.canonical.widget_v2" in str(excinfo.value)

    guard = DuplicateGuard("widgets")
    guard.register("old-widget", "pkg.old", implementation=_impl_alpha)
    guard.supersede("old-widget", "canonical-widget", retired_module="pkg.old_mod")
    with pytest.raises(SupersededRegistrationError, match="canonical-widget"):
        guard.register("old-widget", "pkg.old_mod", implementation=_impl_alpha)


def test_registry_mutations_are_journaled(tmp_path: Path) -> None:
    from bernstein.core.registry_guard import reconstruct_registry_state

    journal_path = tmp_path / ".sdd" / "runtime" / "registry_decisions.jsonl"
    guard = DuplicateGuard("widgets", journal_path=journal_path)

    e1 = guard.register("w1", "pkg.w1", implementation=_impl_alpha)
    guard.register("w2", "pkg.w2", implementation=_impl_beta)
    guard.forget("w2")
    guard.supersede("w1", "w3")
    e3 = guard.register("w3", "pkg.w3", implementation=_impl_beta)

    decisions = guard.decision_records()
    assert [d.action for d in decisions] == ["register", "register", "unregister", "supersede", "register"]

    loaded = load_decision_journal(journal_path)
    assert loaded == decisions

    reconstructed = reconstruct_registry_state(loaded)
    assert list(reconstructed.keys()) == ["w3"]
    assert reconstructed["w3"].module_path == "pkg.w3"
    assert reconstructed["w3"].content_hash == e3.content_hash
    assert e1.key not in reconstructed


def test_schema_and_nested_unordered_fields_hash_identically_across_processes() -> None:
    script = textwrap.dedent("""
        import json
        from dataclasses import dataclass, replace
        from bernstein.agents.registry import AgentDefinition
        from bernstein.core.models import ModelConfig
        from bernstein.core.protocols.schema_registry import SchemaRegistry, SchemaVersion
        from bernstein.core.registry_guard import compute_implementation_hash

        fields = frozenset({"red", "blue", "amber", "green", "pink", "white"})
        schema = SchemaVersion(17, {name: "str" for name in fields}, required_fields=fields)
        def register(value):
            registry = SchemaRegistry()
            registry.register(value)
            return registry._guard.content_hash_for("17")

        @dataclass(frozen=True)
        class Labels:
            values: frozenset[str]

        definition = AgentDefinition("worker", "code", ModelConfig("example", "normal"), "1")
        metadata = {"tags": [{"mixed", frozenset({5, "level", 2}), Labels(fields)}, fields]}
        print(json.dumps([
            register(schema),
            register(replace(schema, required_fields=fields - {"blue"})),
            compute_implementation_hash(replace(definition, metadata=metadata)),
            compute_implementation_hash(replace(definition, metadata={"tags": metadata["tags"][::-1]})),
        ]))
    """)
    results = []
    for seed in ("1", "17", "99"):
        child = subprocess.run(
            [sys.executable, "-c", script],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        results.append(json.loads(child.stdout))

    assert results[0] == results[1] == results[2]
    schema, changed_schema, nested, reordered_list = results[0]
    assert schema != changed_schema
    assert nested != reordered_list


def test_unordered_values_are_distinct_from_sequences_and_literal_mappings() -> None:
    from dataclasses import replace

    from bernstein.core.registry_guard import compute_implementation_hash

    definition = _make_definition("worker")
    values = [frozenset({"blue"}), {"blue"}, ["blue"], ["frozenset", ["blue"]], {"frozenset": ['"blue"']}]
    hashes = {
        compute_implementation_hash(replace(definition, metadata={"other": frozenset(), "tags": value}))
        for value in values
    }
    assert len(hashes) == len(values)


def test_unordered_metadata_preserves_nested_dataclass_types() -> None:
    from dataclasses import dataclass, replace

    @dataclass(frozen=True)
    class Seconds:
        value: int

    @dataclass(frozen=True)
    class Minutes:
        value: int

    @dataclass(frozen=True)
    class Timeout:
        duration: Seconds | Minutes

    def registered_hash(duration: Seconds | Minutes) -> str | None:
        registry = AgentRegistry()
        definition = replace(_make_definition("worker"), metadata={"timeouts": frozenset({Timeout(duration)})})
        registry.register_definition(definition)
        return registry._duplicate_guard.content_hash_for(definition.name)

    seconds = registered_hash(Seconds(30))
    minutes = registered_hash(Minutes(30))
    assert seconds and minutes and seconds != minutes


@pytest.mark.parametrize("action", ["register", "unregister", "supersede"])
def test_journal_failure_leaves_mutation_retryable(tmp_path: Path, action: str) -> None:
    journal = tmp_path / "decisions.jsonl"
    guard = DuplicateGuard("widgets", journal_path=journal)
    guard.register("existing", "pkg.old")

    def mutate() -> None:
        if action == "register":
            guard.register("new", "pkg.new")
        elif action == "unregister":
            guard.forget("existing")
        else:
            guard.supersede("existing", "replacement", retired_module="pkg.old")

    prior_entries = guard.entries()
    prior_history = guard.decision_records()
    saved = journal.rename(tmp_path / "saved.jsonl")
    journal.mkdir()  # An ordinary file cannot be opened here, regardless of user permissions.
    with pytest.raises(OSError):
        mutate()
    journal.rmdir()
    saved.rename(journal)
    assert guard.entries() == prior_entries
    assert guard.decision_records() == load_decision_journal(journal) == prior_history
    assert guard.is_superseded("existing") is None

    mutate()
    assert guard.decision_records() == load_decision_journal(journal)
    assert [row.action for row in guard.decision_records()] == ["register", action]
    assert (guard.entry_for("existing") is not None) == (action == "register")
    assert (guard.entry_for("new") is not None) == (action == "register")
    assert guard.is_superseded("existing") == ("replacement" if action == "supersede" else None)


def test_switching_journals_resumes_each_at_its_last_decision(tmp_path: Path) -> None:
    first, second = tmp_path / "first.jsonl", tmp_path / "second.jsonl"
    guard = DuplicateGuard("widgets")
    guard.register("one", "pkg.one")
    guard.attach_journal(first)
    guard.attach_journal(first)
    guard.register("two", "pkg.two")
    second.mkdir()
    with pytest.raises(OSError):
        guard.attach_journal(second)
    guard.register("three", "pkg.three")
    assert load_decision_journal(first) == guard.decision_records()

    second.rmdir()
    guard.attach_journal(second)
    guard.register("four", "pkg.four")
    guard.attach_journal(first)
    assert load_decision_journal(first) == load_decision_journal(second) == guard.decision_records()


def test_failed_flush_preserves_prior_journal_bytes_and_retry_writes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = tmp_path / "decisions.jsonl"
    original = DuplicateGuard("previous", journal_path=journal)
    original.register("prior", "pkg.prior")
    prior_bytes = journal.read_bytes()
    guard = DuplicateGuard("widgets")
    guard.register("one", "pkg.one")
    guard.register("two", "pkg.two")
    sync = os.fsync

    def fail_first_flush(fd: int) -> None:
        monkeypatch.setattr(os, "fsync", sync)
        raise OSError("synthetic flush failure")

    monkeypatch.setattr(os, "fsync", fail_first_flush)
    with pytest.raises(OSError, match="synthetic flush failure"):
        guard.attach_journal(journal)
    assert journal.read_bytes() == prior_bytes
    guard.attach_journal(journal)
    assert load_decision_journal(journal) == original.decision_records() + guard.decision_records()


def test_agent_registration_and_removal_keep_value_and_guard_together(tmp_path: Path) -> None:
    journal = tmp_path / "decisions.jsonl"
    registry = AgentRegistry(definitions_dir=tmp_path, auto_reload=False)
    registry._duplicate_guard.attach_journal(journal)
    definition = _make_definition("workflow-agent")
    journal.mkdir()
    with pytest.raises(OSError):
        registry.register_definition(definition)
    assert registry.get_definition(definition.name) is None
    journal.rmdir()
    registry.register_definition(definition)

    saved = journal.rename(tmp_path / "saved.jsonl")
    journal.mkdir()
    with pytest.raises(OSError):
        registry.unregister_definition(definition.name)
    assert registry.get_definition(definition.name) is definition
    journal.rmdir()
    saved.rename(journal)
    assert registry.unregister_definition(definition.name)
    assert registry.get_definition(definition.name) is None
    assert [row.action for row in load_decision_journal(journal)] == ["register", "unregister"]


def test_programmatic_replacement_survives_overlapping_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Event

    from bernstein.core.registry_guard import reconstruct_registry_state

    registry = AgentRegistry(definitions_dir=tmp_path)
    guard = registry._duplicate_guard
    journal = tmp_path / "decisions.jsonl"
    guard.attach_journal(journal)
    first = _make_definition("worker")
    second = replace(first, version="2.0.0")
    registry.register_definition(first)
    forgotten, resume = Event(), Event()
    started, registered = Event(), Event()
    forget = guard.forget

    def pause_after_forget(name: str) -> None:
        forget(name)
        forgotten.set()
        assert resume.wait(10)

    def register_second() -> None:
        started.set()
        registry.register_definition(second)
        registered.set()

    monkeypatch.setattr(guard, "forget", pause_after_forget)
    with ThreadPoolExecutor(max_workers=2) as pool:
        removal = pool.submit(registry.unregister_definition, first.name)
        try:
            assert forgotten.wait(10)
            registration = pool.submit(register_second)
            assert started.wait(10)
            # A serialized replacement waits until removal can finish.
            registered.wait(1)
        finally:
            resume.set()
        assert removal.result(timeout=10)
        registration.result(timeout=10)

    assert registry.get_definition(first.name) is second
    decisions = load_decision_journal(journal)
    assert [row.action for row in decisions] == ["register", "unregister", "register"]
    assert guard.entries() == reconstruct_registry_state(decisions)


class TestTriggerSourceAndSchemaRegistryMigrations:
    def test_trigger_source_registry_duplicate_names_modules(self) -> None:
        from bernstein.core.trigger_sources.registry import Registry

        class _DummySourceA:
            def normalize(self, event: Any) -> Any:
                return event

        class _DummySourceB:
            def normalize(self, event: Any) -> Any:
                return event

        registry = Registry()
        registry.register("custom-src", _DummySourceA)  # type: ignore[arg-type]
        with pytest.raises(DuplicateRegistrationError) as excinfo:
            registry.register("custom-src", _DummySourceB)  # type: ignore[arg-type]
        assert "Duplicate trigger source" in str(excinfo.value)
        assert __name__ in str(excinfo.value)

    def test_schema_registry_duplicate_raises_and_records_hash(self) -> None:
        from bernstein.core.protocols.schema_registry import SchemaRegistry, SchemaVersion

        registry = SchemaRegistry()
        v1 = SchemaVersion(version=99, fields={"a": "str"}, required_fields=frozenset({"a"}))
        registry.register(v1)

        with pytest.raises(DuplicateRegistrationError) as excinfo:
            registry.register(v1)
        assert "Duplicate schema version" in str(excinfo.value)
        assert __name__ in str(excinfo.value)
        assert registry._guard.content_hash_for("99") is not None
