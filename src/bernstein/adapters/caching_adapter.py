"""Caching wrapper for CLI adapters to enable prompt prefix deduplication and response reuse."""

from __future__ import annotations

import inspect
import logging
import time
from typing import TYPE_CHECKING, Any

from bernstein.adapters.base import DEFAULT_TIMEOUT_SECONDS, CLIAdapter, SpawnResult, accepts_keyword
from bernstein.core.prompt_caching import (
    CacheBreakCorrelator,
    CacheBreakEvent,
    CacheBreakReason,
    PromptCachingManager,
)
from bernstein.core.semantic_cache import ResponseCacheManager

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.adapters.plugin_sdk import AdapterPluginInfo
    from bernstein.core.config.platform_compat import ProcessReapReceipt
    from bernstein.core.models import ModelConfig
    from bernstein.core.security.permission_rules import PermissionRule

logger = logging.getLogger(__name__)

# Shared correlator for all CachingAdapter instances in the same process.
# Cross-agent systemic detection requires a single shared buffer so that
# breaks from different agents are correlated against each other.
_CORRELATOR: CacheBreakCorrelator = CacheBreakCorrelator()


# These model-call members already exist on CLIAdapter, so __getattr__ cannot
# delegate them. In particular, the inherited invoke is a spawn-only stub.
_MODEL_CALL_ATTRIBUTES = frozenset(
    {
        "invoke",
        "model_version",
        "model_version_for",
        "parameter_schema",
        "parameter_schema_version",
        "validate_parameters",
    }
)


class CachingAdapter(CLIAdapter):
    """Wraps a CLIAdapter to enable prompt caching and response reuse.

    Intercepts spawn calls to:
    - Extract and deduplicate system prompt prefixes
    - Track cache break events with cross-agent systemic correlation
    - Skip spawn if a verified response hit is found (Cosine >= 0.95)

    Args:
        inner_adapter: The underlying CLIAdapter to wrap.
        workdir: Project working directory for cache storage.
        ttl_seconds: Time-to-live for response cache entries in seconds.
        correlator: Optional CacheBreakCorrelator; defaults to the module-level
            shared instance.  Pass an explicit instance in tests to avoid
            cross-test state bleed.
    """

    def __init__(
        self,
        inner_adapter: CLIAdapter,
        workdir: Path,
        ttl_seconds: int = 3600,
        *,
        correlator: CacheBreakCorrelator | None = None,
    ) -> None:
        super().__init__()
        self._inner = inner_adapter
        self._caching_mgr = PromptCachingManager(workdir)
        self._cache_break_path = workdir / ".sdd" / "metrics" / "cache_breaks.jsonl"
        self._response_cache = ResponseCacheManager(workdir, ttl_seconds=float(ttl_seconds))
        self._correlator = correlator if correlator is not None else _CORRELATOR

    @property
    def __wrapped__(self) -> CLIAdapter:
        """Expose the adapter whose registered model operation this wrapper carries."""
        return self._inner

    def __getattribute__(self, name: str) -> Any:
        # Relay the live declaration as well as the executing methods. A class
        # variable such as parameter_schema may be replaced after construction.
        if name in _MODEL_CALL_ATTRIBUTES:
            inner = object.__getattribute__(self, "_inner")
            return getattr(inner, name)
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _MODEL_CALL_ATTRIBUTES and "_inner" in self.__dict__:
            setattr(self._inner, name, value)
        else:
            super().__setattr__(name, value)

    @property
    def enforces_permission_rules(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Whether the wrapped adapter applies ``permission_rules:``."""
        return self._inner.enforces_permission_rules

    def set_permission_rules(self, rules: list[PermissionRule], operator_root: Path) -> None:
        """Hand the rules to the adapter that does the spawning."""
        self._inner.set_permission_rules(rules, operator_root)

    def _record_cache_break(self, event: CacheBreakEvent) -> None:
        """Append a cache break event to the JSONL file and correlate across agents.

        Writes the event to ``.sdd/metrics/cache_breaks.jsonl`` then passes it
        to the shared :class:`CacheBreakCorrelator`.  If two or more agents
        share the same ``component_fingerprint`` within the correlation window,
        the group is labelled *systemic* in structured logs.

        Args:
            event: The cache break event to record.
        """
        self._cache_break_path.parent.mkdir(parents=True, exist_ok=True)
        with self._cache_break_path.open("a") as f:
            f.write(event.to_json_line() + "\n")

        correlation = self._correlator.add_event(event)
        # ``new_cache_key`` is a hash of prompt prefix bytes (not a
        # credential); ``delta_tokens`` is an LLM-token count.
        # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
        logger.info(
            "Cache break: reason=%s, key=%s, delta_tokens=%s, break_label=%s",
            event.reason.value,
            event.new_cache_key[:8],
            event.estimated_token_delta,
            correlation.label,
            extra={
                "break_label": correlation.label,
                "fingerprint": correlation.fingerprint,
                "agent_count": len(correlation.agent_ids),
                "is_systemic": correlation.is_systemic,
                "reason_class": event.reason.value,
            },
        )

    def spawn(
        self,
        *,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        task_scope: str = "medium",
        budget_multiplier: float = 1.0,
        system_addendum: str = "",
        multimodal_context: Any | None = None,
        task_id: str = "",
        task_title: str = "",
        task_titles: list[str] | None = None,
        explicit_max_turns: int | None = None,
        owned_files: list[str] | None = None,
    ) -> SpawnResult:
        """Spawn agent with caching: process prompt, check response cache, then delegate.

        Args:
            prompt: Full agent prompt.
            workdir: Working directory for the agent.
            model_config: Model configuration.
            session_id: Session ID for the agent.
            mcp_config: Optional MCP configuration.
            timeout_seconds: Timeout before killing the agent process.

        Returns:
            SpawnResult (pid=0 if cache hit, otherwise from the inner adapter).
        """
        # 1. Prompt prefix caching (Anthropic-style) - pass session_id for per-agent tracking
        cache_res = self._caching_mgr.process_prompt(prompt, session_id=session_id)

        # 2. Emit cache break event when prefix is new
        if cache_res.is_new_prefix and not cache_res.expected_drop_reason:
            import hashlib as _hashlib

            # The component fingerprint is a short hash of the reason class and
            # new cache key - agents that receive the same upstream change (e.g.
            # same template update) will produce identical fingerprints, enabling
            # cross-agent systemic-break correlation.
            _reason = CacheBreakReason.SYSTEM
            _fingerprint = _hashlib.sha256(f"{_reason.value}:{cache_res.cache_key}".encode()).hexdigest()[:16]

            event = CacheBreakEvent(
                timestamp=time.time(),
                reason=_reason,
                old_cache_key=None,
                new_cache_key=cache_res.cache_key,
                estimated_token_delta=cache_res.prefix_tokens,
                session_id=session_id,
                model_name=getattr(model_config, "model_name", ""),
                provider_name=getattr(model_config, "provider", ""),
                component_fingerprint=_fingerprint,
            )
            self._record_cache_break(event)

        logger.debug(
            "Prompt cache: key=%s, is_new=%s, hit_count=%s, reuse_savings=%s%%",
            cache_res.cache_key[:8],
            cache_res.is_new_prefix,
            cache_res.hit_count,
            "90" if not cache_res.is_new_prefix else "0",
        )
        self._caching_mgr.save_manifest()

        # 3. Response caching (Skip execution)
        # Use first 100 chars as title heuristic for the task key
        key = self._response_cache.task_key(
            role=self._inner.name(),
            title=prompt[:100].strip(),
            description=prompt,
        )
        # The key does not cover declared files, so a call that hands some to
        # the inner adapter is never answered from the cache. It is not looked
        # up either: a lookup that finds an entry counts as a saved call.
        declares_files = bool(owned_files) and accepts_keyword(
            inspect.signature(self._inner.spawn).parameters, "owned_files"
        )
        cached_entry, similarity = (None, 0.0) if declares_files else self._response_cache.lookup_entry(key)

        if multimodal_context is None and cached_entry and cached_entry.verified:
            logger.info(
                "Response cache hit (similarity=%.3f) for session %s -- skipping spawn",
                similarity,
                session_id,
            )
            # Return a "virtual" spawn result with PID 0.
            # Orchestrator handles PID 0 as a completed task from cache.
            return SpawnResult(
                pid=0,
                log_path=workdir / f"{session_id}.log",
            )

        # 4. Cache miss: delegate to inner adapter.
        # Forward ALL kwargs from the base CLIAdapter.spawn interface explicitly
        # so that type checkers catch future drift - missing budget_multiplier
        # or system_addendum silently broke retry budgets and role-scoped
        # system prompts.
        # Task identity sits outside the base interface, so it is relayed
        # only when the inner adapter's spawn() accepts it - the same
        # signature gate the spawner applies. Production always wraps the
        # adapter in this class, so without the relay the spawner would gate
        # on the wrapper's signature and the identity would never reach an
        # inner adapter that wants it. explicit_max_turns hits the same wall:
        # the spawner forwards it gated on *this* wrapper's signature, so a
        # missing parameter here makes the operator's per-task turn cap
        # silently vanish on every cached spawn while the fallback warning
        # blames the inner adapter, which actually supports it.
        _identity_kwargs: dict[str, Any] = {}
        _inner_params = inspect.signature(self._inner.spawn).parameters
        if task_id and "task_id" in _inner_params:
            _identity_kwargs["task_id"] = task_id
        if task_title and "task_title" in _inner_params:
            _identity_kwargs["task_title"] = task_title
        if task_titles and "task_titles" in _inner_params:
            _identity_kwargs["task_titles"] = task_titles
        if explicit_max_turns is not None:
            if "explicit_max_turns" in _inner_params:
                _identity_kwargs["explicit_max_turns"] = explicit_max_turns
            else:
                # Inner adapter cannot carry the cap; drop it quietly at
                # debug level. The spawner's warning can no longer fire here
                # (its gate now sees the wrapper's accepting signature), so
                # this is the only trace that the cap was not applied.
                logger.debug(
                    "CachingAdapter: inner adapter %s spawn() does not accept explicit_max_turns; dropping cap %d",
                    self._inner.name(),
                    explicit_max_turns,
                )
        if declares_files:
            _identity_kwargs["owned_files"] = owned_files
        return self._inner.spawn(
            prompt=prompt,
            workdir=workdir,
            model_config=model_config,
            session_id=session_id,
            mcp_config=mcp_config,
            timeout_seconds=timeout_seconds,
            task_scope=task_scope,
            budget_multiplier=budget_multiplier,
            system_addendum=system_addendum,
            multimodal_context=multimodal_context,
            **_identity_kwargs,
        )

    def name(self) -> str:
        """Return inner adapter's name."""
        return self._inner.name()

    @property
    def model_vendor(self) -> str:
        """Forward the wrapped adapter's declared model vendor, if any.

        ``CLIAdapter`` declares ``model_vendor`` as a class attribute, so
        normal lookup finds the base default ("") and :meth:`__getattr__`
        never fires. A caching-wrapped spawn would otherwise lose the
        vendor declaration and journal no ``model_provider``.
        """
        return getattr(self._inner, "model_vendor", "") or ""

    @model_vendor.setter
    def model_vendor(self, vendor: str) -> None:
        self._inner.model_vendor = vendor

    def plugin_info(self) -> AdapterPluginInfo:
        """Delegate plugin metadata to the wrapped adapter.

        Capability gates (e.g. ``ensure_sampling_params_supported``)
        duck-type on ``plugin_info`` to read declared capabilities, so the
        caching wrapper must be transparent here or the inner adapter's
        capabilities become invisible and valid spawns are refused.

        Raises:
            AttributeError: When the wrapped adapter is not a plugin
                adapter (has no ``plugin_info``), so callers see exactly
                the behaviour of the unwrapped adapter.
        """
        return self._inner.plugin_info()  # type: ignore[attr-defined]

    def is_alive(self, pid: int) -> bool:
        """Delegate to inner adapter (always False for cached PID 0)."""
        if pid == 0:
            return False
        return self._inner.is_alive(pid)

    def kill(self, pid: int) -> ProcessReapReceipt:
        """Delegate to the inner adapter or record a cached no-op reap."""
        if pid == 0:
            return super().kill(pid)
        return self._inner.kill(pid)

    def detect_tier(self) -> Any:
        """Delegate to inner adapter."""
        return self._inner.detect_tier()

    def __getattr__(self, name: str) -> Any:
        """Fall back to the wrapped adapter for any attribute not found here.

        ``CLIAdapter`` subclasses declare capability flags as plain class
        attributes (e.g. ``consumes_heartbeat_dir``, and any future
        capability flag not yet known to this wrapper). Callers duck-type
        on those attributes via ``getattr(adapter, "flag", False)``.
        Without this delegation, wrapping an adapter in ``CachingAdapter``
        silently resets every such flag to its ``getattr`` default because
        Python attribute lookup never reaches the inner adapter's class -
        the capability appears to vanish with no error (bug #11: the
        spawner stopped injecting ``heartbeat_dir`` for every
        caching-wrapped openai_agents spawn, orphaning heartbeats in the
        worktree and triggering false ``no_heartbeat`` kills).

        ``__getattr__`` only fires when normal attribute lookup (instance
        ``__dict__`` plus the ``CachingAdapter``/``CLIAdapter`` MRO) fails,
        so it never shadows an attribute or method this class already
        defines - it is a pure fallback, not an override.

        Raises:
            AttributeError: When the wrapped adapter also lacks the
                attribute, matching the error Python would give for a
                direct lookup on this class.
        """
        try:
            inner = self.__dict__["_inner"]
        except KeyError:
            raise AttributeError(name) from None
        return getattr(inner, name)
