"""Unit tests for CachingAdapter prompt-prefix caching and response reuse wrapper."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest.mock import MagicMock, create_autospec

import pytest
from bernstein.core.models import ModelConfig
from bernstein.core.platform_compat import ProcessReapReceipt
from bernstein.core.semantic_cache import ResponseCacheManager

from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.adapters.caching_adapter import CachingAdapter
from bernstein.core.agents.multimodal import ModalityType, MultiModalContext, MultiModalInput


@pytest.fixture
def mock_inner() -> MagicMock:
    """Mock CLIAdapter that records spawn calls."""
    inner = MagicMock(spec=CLIAdapter)
    inner.name.return_value = "mock-adapter"
    inner.spawn.return_value = SpawnResult(pid=1234, log_path=Path("/tmp/agent.log"))
    inner.is_rate_limited.return_value = False
    return inner


@pytest.fixture
def adapter(mock_inner: MagicMock, tmp_path: Path) -> CachingAdapter:
    """CachingAdapter instance with temp workdir."""
    return CachingAdapter(mock_inner, tmp_path)


def _model_config(model: str) -> ModelConfig:
    """Build a ModelConfig for caching-adapter tests."""

    return ModelConfig(model=model, effort="high")


def _response_cache(adapter: CachingAdapter) -> ResponseCacheManager:
    """Access the adapter response cache for white-box cache tests."""
    return cast(ResponseCacheManager, cast(Any, adapter)._response_cache)


def test_cache_miss_delegates_to_inner(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    """Verify that a cache miss calls the inner adapter's spawn."""
    res = adapter.spawn(
        prompt="Initial task",
        workdir=Path("/tmp"),
        model_config=_model_config("sonnet"),
        session_id="session-1",
    )

    assert res.pid == 1234
    assert mock_inner.spawn.call_count == 1


def test_cache_hit_returns_pid_0_without_inner_call(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    """Verify that a verified cache hit returns PID 0 and skips inner spawn."""
    prompt = "Identical task content"

    # 1. First run: cache miss, stores result (if we manually store it)
    cache = _response_cache(adapter)
    cache.store(
        cache.task_key("mock-adapter", prompt[:100], prompt),
        "Result summary",
        verified=True,
    )
    cache.save()

    # 2. Second run: should be a hit
    res = adapter.spawn(
        prompt=prompt,
        workdir=Path("/tmp"),
        model_config=_model_config("sonnet"),
        session_id="session-2",
    )

    assert res.pid == 0
    # Inner spawn should NOT have been called (it was only called by Orchestrator usually,
    # but here we are testing the adapter's own bypass).
    assert mock_inner.spawn.call_count == 0


def test_multimodal_context_delegates_even_on_cache_hit(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    """Multimodal context is part of task input and must reach the inner adapter."""
    prompt = "Inspect attached screenshot"
    context = MultiModalContext(
        inputs=(
            MultiModalInput(
                modality=ModalityType.IMAGE,
                content_base64="ZmFrZQ==",
                mime_type="image/png",
                description="screenshot",
            ),
        ),
        primary_modality=ModalityType.IMAGE,
    )
    cache = _response_cache(adapter)
    cache.store(
        cache.task_key("mock-adapter", prompt[:100], prompt),
        "Cached text-only result",
        verified=True,
    )
    cache.save()

    res = adapter.spawn(
        prompt=prompt,
        workdir=Path("/tmp"),
        model_config=_model_config("sonnet"),
        session_id="session-2",
        multimodal_context=context,
    )

    assert res.pid == 1234
    assert mock_inner.spawn.call_count == 1
    assert mock_inner.spawn.call_args.kwargs["multimodal_context"] is context


def test_ttl_expiry_causes_re_delegation(tmp_path: Path, mock_inner: MagicMock) -> None:
    """Verify that cache hits expire after TTL."""
    prompt = "Temporary task"

    # Create short-lived adapter
    adapter = CachingAdapter(mock_inner, tmp_path, ttl_seconds=1)

    # 1. Store verified entry
    cache = _response_cache(adapter)
    cache.store(
        cache.task_key("mock-adapter", prompt[:100], prompt),
        "Result summary",
        verified=True,
    )
    cache.save()

    # 2. Immediate hit
    res1 = adapter.spawn(prompt=prompt, workdir=Path("/tmp"), model_config=_model_config("s"), session_id="s1")
    assert res1.pid == 0
    assert mock_inner.spawn.call_count == 0

    # 3. Wait for TTL expiry
    time.sleep(1.1)

    # 4. Should be a miss now
    res2 = adapter.spawn(prompt=prompt, workdir=Path("/tmp"), model_config=_model_config("s"), session_id="s2")
    assert res2.pid == 1234
    assert mock_inner.spawn.call_count == 1


def test_unverified_cache_entry_is_ignored(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    """Verify that unverified cache entries (failed/in-progress) are ignored."""
    prompt = "Unverified task"

    # Store unverified entry
    cache = _response_cache(adapter)
    cache.store(
        cache.task_key("mock-adapter", prompt[:100], prompt),
        "Failed summary",
        verified=False,
    )
    cache.save()

    # Should still delegate to inner adapter
    res = adapter.spawn(prompt=prompt, workdir=Path("/tmp"), model_config=_model_config("s"), session_id="s1")
    assert res.pid == 1234
    assert mock_inner.spawn.call_count == 1


def test_kill_delegates_receipt_for_real_pid(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    """Real processes retain the wrapped adapter's reap receipt."""
    expected = ProcessReapReceipt(
        pgid=1234,
        os_name="linux",
        method="posix_process_group",
        delivered=True,
        escalated=False,
        grace_seconds=3.0,
        confirmed_dead=True,
    )
    mock_inner.kill.return_value = expected
    base_typed: CLIAdapter = adapter

    receipt = base_typed.kill(1234)

    assert receipt is expected
    assert receipt.pgid == 1234
    mock_inner.kill.assert_called_once_with(1234)


def test_kill_returns_noop_receipt_for_cached_pid(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    """A virtual cache-hit PID records the skipped reap without signalling the inner adapter."""
    base_typed: CLIAdapter = adapter

    receipt = base_typed.kill(0)

    assert receipt.pgid == 0
    assert receipt.delivered is False
    assert receipt.escalated is False
    assert receipt.confirmed_dead is False
    mock_inner.kill.assert_not_called()


def test_is_alive_always_false_for_pid_0(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    """Verify is_alive logic for virtual PIDs."""
    assert not adapter.is_alive(0)
    assert mock_inner.is_alive.call_count == 0

    mock_inner.is_alive.return_value = True
    assert adapter.is_alive(1234)
    mock_inner.is_alive.assert_called_with(1234)


def test_spawn_forwards_budget_multiplier_and_system_addendum(
    adapter: CachingAdapter,
    mock_inner: MagicMock,
) -> None:
    """Regression for audit-129: cache miss must forward all base-interface kwargs.

    The wrapper previously dropped ``budget_multiplier`` and ``system_addendum``
    when delegating to the inner adapter, silently disabling retry budget
    scaling and role-scoped system prompt injection.
    """
    res = adapter.spawn(
        prompt="task that will miss the cache",
        workdir=Path("/tmp"),
        model_config=_model_config("sonnet"),
        session_id="audit-129",
        budget_multiplier=2.5,
        system_addendum="x",
    )

    assert res.pid == 1234
    assert mock_inner.spawn.call_count == 1

    kwargs = mock_inner.spawn.call_args.kwargs
    assert kwargs["budget_multiplier"] == pytest.approx(2.5)
    assert kwargs["system_addendum"] == "x"
    # Sanity: other kwargs from the base interface are still forwarded.
    assert kwargs["prompt"] == "task that will miss the cache"
    assert kwargs["session_id"] == "audit-129"
    assert kwargs["task_scope"] == "medium"


def test_forwards_consumes_heartbeat_dir_flag_from_inner(tmp_path: Path) -> None:
    """Regression for bug #11: capability flags must survive the wrapper.

    ``CachingAdapter`` previously exposed only the attributes/methods it
    explicitly defined, so ``getattr(wrapped, "consumes_heartbeat_dir",
    False)`` always returned the default ``False`` even when the wrapped
    adapter declared ``consumes_heartbeat_dir = True`` (e.g. openai_agents).
    That silently disabled heartbeat_dir injection for every caching-wrapped
    spawn, orphaning heartbeats in the worktree and causing false
    no_heartbeat kills. ``__getattr__`` delegation must make the flag
    visible through the wrapper.
    """
    inner = MagicMock(spec=CLIAdapter)
    inner.name.return_value = "mock-adapter"
    inner.consumes_heartbeat_dir = True

    wrapped = CachingAdapter(inner, tmp_path)

    assert getattr(wrapped, "consumes_heartbeat_dir", False) is True


def test_does_not_forward_flag_when_inner_lacks_it(tmp_path: Path) -> None:
    """Adapters that never declared the flag still default to False."""
    inner = MagicMock(spec=CLIAdapter)
    inner.name.return_value = "mock-adapter"

    wrapped = CachingAdapter(inner, tmp_path)

    assert getattr(wrapped, "consumes_heartbeat_dir", False) is False


def test_unknown_attribute_still_raises_attribute_error(adapter: CachingAdapter) -> None:
    """__getattr__ delegation must not swallow genuinely missing attributes."""
    with pytest.raises(AttributeError):
        _ = adapter.definitely_not_a_real_attribute


def test_concurrency_safe_spawns(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    """Verify that multiple threads can safely spawn through the adapter."""
    import threading

    prompt = "Shared concurrent task"
    results: list[SpawnResult] = []
    errors: list[Exception] = []

    def target() -> None:
        try:
            res = adapter.spawn(
                prompt=prompt,
                workdir=Path("/tmp"),
                model_config=_model_config("sonnet"),
                session_id=f"thread-{threading.get_ident()}",
            )
            results.append(res)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=target) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(results) == 10
    # Should only have spawned once in the inner adapter if they all hit the cache,
    # or multiple times if they raced before first write.
    # The key is that it didn't crash.
    assert mock_inner.spawn.call_count > 0


def test_model_vendor_forwards_the_wrapped_adapter_declaration(tmp_path: Path) -> None:
    """A caching-wrapped spawn must not lose the adapter's model vendor."""
    inner = MagicMock(spec=CLIAdapter)
    inner.model_vendor = "anthropic"
    adapter = CachingAdapter(inner, tmp_path)

    assert adapter.model_vendor == "anthropic"


def test_model_vendor_assignment_updates_the_wrapped_adapter(adapter: CachingAdapter, mock_inner: MagicMock) -> None:
    adapter.model_vendor = "anthropic"

    assert mock_inner.model_vendor == adapter.model_vendor == "anthropic"


def test_model_vendor_defaults_to_empty_when_the_inner_adapter_declares_none(tmp_path: Path) -> None:
    """An undeclared vendor stays empty rather than guessing a name."""
    inner = MagicMock(spec=CLIAdapter)
    inner.model_vendor = ""
    adapter = CachingAdapter(inner, tmp_path)

    assert adapter.model_vendor == ""


def test_spawn_relays_task_titles_when_inner_adapter_accepts_it(tmp_path: Path) -> None:
    """Grouped mock spawns must receive every batched task title through CachingAdapter."""
    received: dict[str, Any] = {}

    class _BatchAwareAdapter(CLIAdapter):
        def name(self) -> str:
            return "mock"

        def spawn(
            self,
            *,
            prompt: str,
            workdir: Path,
            model_config: ModelConfig,
            session_id: str,
            mcp_config: dict[str, Any] | None = None,
            timeout_seconds: int = 60,
            task_scope: str = "medium",
            budget_multiplier: float = 1.0,
            system_addendum: str = "",
            multimodal_context: Any | None = None,
            task_id: str = "",
            task_title: str = "",
            task_titles: list[str] | None = None,
        ) -> SpawnResult:
            received["task_title"] = task_title
            received["task_titles"] = task_titles
            return SpawnResult(pid=123, log_path=workdir / "mock.log")

    adapter = CachingAdapter(_BatchAwareAdapter(), tmp_path)
    adapter.spawn(
        prompt="Batched tasks",
        workdir=tmp_path,
        model_config=_model_config("mock"),
        session_id="batch-1",
        task_id="t1",
        task_title="Task A",
        task_titles=["Task A", "Task B"],
    )

    assert received == {"task_title": "Task A", "task_titles": ["Task A", "Task B"]}


class _SchemaFixture(CLIAdapter):
    parameter_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"temperature": {"type": "number", "maximum": 1}},
        "additionalProperties": False,
    }
    parameter_schema_version = "schema-a"
    model_version = "model-a"

    def name(self) -> str:
        return "Pretty fixture"

    def model_version_for(self, model: str) -> str:
        return f"{model}/{self.model_version}"

    def validate_parameters(self, parameters):
        normalized = super().validate_parameters(parameters)
        return {"temperature": normalized.get("temperature", 0.25)}

    def spawn(self, **kwargs):
        raise AssertionError("the fixture does not launch workers")


class _InvocableSchemaFixture(_SchemaFixture):
    def invoke(self, *, model, input_text, parameters):
        return f"{model}/{parameters['temperature']}"


def test_cached_adapter_relays_live_schema_validator_and_resolved_model_version(tmp_path: Path) -> None:
    from bernstein.core.cost.model_call_ledger import begin_adapter_call

    inner = _SchemaFixture()
    wrapped = CachingAdapter(inner, tmp_path)
    assert wrapped.parameter_schema == inner.parameter_schema
    assert wrapped.parameter_schema_version == "schema-a"
    with pytest.raises(ValueError, match="Invalid parameters"):
        begin_adapter_call(
            tmp_path / ".sdd",
            adapter=wrapped,
            adapter_id="fixture",
            capability_id="agent.spawn",
            model="local",
            parameters={"temperature": 1.5},
        )
    inner.parameter_schema_version = "schema-b"
    inner.model_version = "model-b"
    assert wrapped.model_version == "model-b" and wrapped.parameter_schema_version == "schema-b"
    record = begin_adapter_call(
        tmp_path / ".sdd", adapter=wrapped, adapter_id="fixture", capability_id="agent.spawn", model="local"
    )
    assert (record.parameters, record.parameter_schema_version, record.model_version) == (
        {"temperature": 0.25},
        "schema-b",
        "local/model-b",
    )


def test_wrapped_direct_adapter_shares_registered_identity_and_spawn_only_remains_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bernstein.adapters.registry import _ADAPTERS
    from bernstein.core.cost.model_call_ledger import ModelCallLedger

    ledger = ModelCallLedger(tmp_path / ".sdd")
    inner = _InvocableSchemaFixture()
    monkeypatch.setitem(_ADAPTERS, "wrapped-test", inner)
    wrapped = CachingAdapter(inner, tmp_path)
    record = wrapped.invoke_recorded(ledger=ledger, capability_id="test", model="local", input_text="hello")
    assert (record.adapter_id, record.output_text) == ("wrapped-test", "local/0.25")
    assert ledger.replay_adapter(record.id, adapter=inner).output_text == record.output_text
    assert ledger.replay_adapter(record.id, adapter=CachingAdapter(wrapped, tmp_path)).output_text == record.output_text
    with pytest.raises(NotImplementedError, match="direct"):
        CachingAdapter(_SchemaFixture(), tmp_path).invoke_recorded(
            ledger=ledger, capability_id="test", model="local", input_text="hello"
        )
    assert len(ledger.list_records()) == 3


def test_spawn_relays_owned_files_only_to_an_inner_adapter_that_accepts_them(tmp_path: Path) -> None:
    class _Inner(_SchemaFixture):
        received: ClassVar[list[list[str] | None]] = []

        def spawn(self, *, owned_files: list[str] | None = None, **kwargs: Any) -> SpawnResult:
            self.received.append(owned_files)
            return SpawnResult(pid=1, log_path=tmp_path / "a.log")

    plain = create_autospec(CLIAdapter, instance=True)
    plain.spawn.return_value = SpawnResult(pid=2, log_path=tmp_path / "b.log")
    plain.name.return_value = "plain"
    for inner in (_Inner(), plain):
        CachingAdapter(inner, tmp_path).spawn(
            prompt=f"task for {inner.name()}",
            workdir=tmp_path,
            model_config=_model_config("sonnet"),
            session_id="s1",
            owned_files=["a.py"],
        )
    assert _Inner.received == [["a.py"]]
    assert "owned_files" not in plain.spawn.call_args.kwargs


def test_cache_answers_only_a_call_that_hands_the_inner_adapter_no_declared_files(tmp_path: Path) -> None:
    class _Takes(_SchemaFixture):
        def spawn(self, *, owned_files: list[str] | None = None, **kwargs: Any) -> SpawnResult:
            return SpawnResult(pid=1, log_path=tmp_path / "a.log")

    class _PositionalOnly(_SchemaFixture):
        def spawn(self, owned_files: list[str] | None = None, /, **kwargs: Any) -> SpawnResult:
            assert "owned_files" not in kwargs
            return SpawnResult(pid=2, log_path=tmp_path / "b.log")

    def spawn(inner: CLIAdapter, owned_files: list[str] | None) -> tuple[int, int]:
        """The pid, and how many calls the cache says it has saved."""
        wrapper = CachingAdapter(inner, tmp_path)
        cache = _response_cache(wrapper)
        cache.store(cache.task_key(inner.name(), "task", "task"), "done", verified=True)
        saved = cache.get_stats()["total_saved_calls"]
        pid = wrapper.spawn(
            prompt="task",
            workdir=tmp_path,
            model_config=_model_config("sonnet"),
            session_id="s1",
            owned_files=owned_files,
        ).pid
        return pid, cache.get_stats()["total_saved_calls"] - saved

    assert spawn(_Takes(), ["a.py"]) == (1, 0)
    assert spawn(_Takes(), None) == (0, 1)
    assert spawn(_PositionalOnly(), ["a.py"]) == (0, 1)
    # A cache miss must not pass the keyword to a positional-only parameter.
    result = CachingAdapter(_PositionalOnly(), tmp_path).spawn(
        prompt="another task",
        workdir=tmp_path,
        model_config=_model_config("sonnet"),
        session_id="s2",
        owned_files=["a.py"],
    )
    assert result.pid == 2
