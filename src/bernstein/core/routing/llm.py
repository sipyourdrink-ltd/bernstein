"""Async native LLM client for Bernstein manager and external models."""

from __future__ import annotations

import asyncio as _asyncio
import json
import logging
import os
import tempfile
import time
import urllib.request as _urllib_request
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from openai import AsyncOpenAI
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

API_PROVIDERS = frozenset({"openrouter", "openrouter_free", "oxen", "together", "g4f", "openai"})

_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


class LLMSettings(BaseSettings):
    """Configuration for external LLM providers."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openrouter_api_key_paid: str | None = None
    openrouter_api_key_free: str | None = None

    oxen_api_key: str | None = None
    oxen_base_url: str = "https://hub.oxen.ai/api"

    togetherai_user_key: str | None = None

    g4f_api_key: str | None = None
    g4f_base_url: str = "https://g4f.space/v1"

    openai_api_key: str | None = None
    openai_base_url: str | None = None

    tavily_api_key: str | None = None


def _resolve_provider_config(provider: str, settings: LLMSettings) -> tuple[str, str]:
    """Resolve a provider name to (base_url, api_key).

    Args:
        provider: Provider name.
        settings: LLM settings with API keys.

    Returns:
        Tuple of (base_url, api_key).

    Raises:
        ValueError: If the provider is unknown or unconfigured.
    """
    _PROVIDER_MAP: dict[str, tuple[str, str | None, str]] = {
        "openrouter": (_OPENROUTER_BASE_URL, None, "OPENROUTER_API_KEY_PAID"),
        "oxen": ("", None, "OXEN_API_KEY"),
        "together": ("https://api.together.xyz/v1", None, "TOGETHERAI_USER_KEY"),
        "g4f": ("", None, "G4F_API_KEY"),
    }

    if provider == "openrouter":
        if not settings.openrouter_api_key_paid:
            raise ValueError("Missing OPENROUTER_API_KEY_PAID")
        return _OPENROUTER_BASE_URL, settings.openrouter_api_key_paid

    if provider == "openrouter_free":
        api_key = settings.openrouter_api_key_free or settings.openrouter_api_key_paid
        if not api_key:
            raise ValueError("Missing Free OpenRouter API key")
        return _OPENROUTER_BASE_URL, api_key

    key_configs: dict[str, tuple[str, str | None, str]] = {
        "oxen": (settings.oxen_base_url, settings.oxen_api_key, "OXEN_API_KEY"),
        "together": ("https://api.together.xyz/v1", settings.togetherai_user_key, "TOGETHERAI_USER_KEY"),
        "g4f": (settings.g4f_base_url, settings.g4f_api_key, "G4F_API_KEY"),
    }

    if provider in key_configs:
        base_url, api_key, env_name = key_configs[provider]
        if not api_key:
            raise ValueError(f"Missing {env_name}")
        return base_url, api_key

    if settings.openai_api_key:
        return settings.openai_base_url or "https://api.openai.com/v1", settings.openai_api_key

    raise ValueError(f"Unknown or unconfigured provider: {provider}")


def get_client(provider: str) -> AsyncOpenAI:
    """Return a configured AsyncOpenAI client for the given provider."""
    settings = LLMSettings()
    base_url, api_key = _resolve_provider_config(provider, settings)
    return AsyncOpenAI(base_url=base_url, api_key=api_key)


# Known CLI binaries: the arguments before the prompt, the model flag, and the
# arguments that keep the call to a single answer. The prompts hold text from the
# project and from agents, so each CLI gets no auto-approval and has these tools
# switched off:
#
# * claude: no built-in tools, no MCP servers, only the operator's own settings,
#   no hooks, no auto memory and no "@path" file mentions.
# * codex: the features in _CODEX_OFF, web search and request_user_input
#   disabled, read-only sandbox, no execpolicy rules. apply_patch and, for some
#   setups, tool_search can still be offered, and it has no option that turns off
#   the MCP servers of the operator's config.toml alone.
# * gemini: a policy that denies every tool (added per call, see _GEMINI_DENY).
# * qwen: no customizations, and the first tool call ends the run.
# * aider: ask mode, which edits nothing.
# * goose: GOOSE_MODE=chat. No documented option removes its tools for one run.
#
# A CLI too old to know one of these options exits with an error.
#
# The claude CLI replaces "@path" in a prompt with the content of that file before
# the model runs. The tool list does not cover that, and the block on outside reads
# covers only paths it refuses, so not the working directory or the directories the
# operator's settings add. The variable that turns mentions off needs CLI 2.1.299,
# the block 2.1.257; older ones ignore them without an error. The variables go into
# the settings and into the environment of the process: when the desktop app or a
# self-hosted runner starts the process, an inherited value wins over --settings.
_CLAUDE_ENV: dict[str, str] = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1",
}
_CLAUDE_SETTINGS = json.dumps(
    {
        "disableAllHooks": True,
        "autoMemoryEnabled": False,
        "env": _CLAUDE_ENV,
        "permissions": {"blockReadsOutsideWorkingDirectories": True},
    }
)

# Feature flags of codex that are turned off because they bring tools. Web search
# and request_user_input are not feature flags; _CLI_FLAGS turns them off with
# config values.
_CODEX_OFF: tuple[str, ...] = (
    "shell_tool",
    "apps",
    "plugins",
    "remote_plugin",
    "hooks",
    "multi_agent",
    "view_image",
    "image_generation",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "in_app_browser",
    "computer_use",
    "goals",
)

_CLI_TIMEOUT_SECONDS = 120

_CLI_FLAGS: dict[str, tuple[str, str, list[str]]] = {
    "gemini": ("-p", "-m", ["--approval-mode", "default", "--skip-trust"]),
    # qwen takes the prompt as a positional argument.
    "qwen": ("", "--model", ["--approval-mode", "default", "--safe-mode", "--max-tool-calls", "0"]),
    "codex": (
        "exec",
        "--model",
        [
            "--sandbox",
            "read-only",
            *(arg for feature in _CODEX_OFF for arg in ("--disable", feature)),
            "-c",
            'web_search="disabled"',
            "-c",
            "tools.experimental_request_user_input.enabled=false",
            "--skip-git-repo-check",
            "--ignore-rules",
            "--ephemeral",
        ],
    ),
    # goose takes the prompt under its ``run`` subcommand; ``--prompt`` is not
    # a flag it defines, and without ``run`` there is no subcommand to parse.
    "goose": ("run --text", "--model", ["--no-session"]),
    "aider": (
        "--message",
        "--model",
        [
            "--chat-mode",
            "ask",
            "--no-git",
            "--no-auto-commits",
            "--no-auto-lint",
            "--no-suggest-shell-commands",
            "--no-detect-urls",
        ],
    ),
    "claude": (
        "--print -p",
        "--model",
        [
            "--output-format",
            "text",
            "--max-turns",
            "1",
            "--setting-sources",
            "user",
            "--settings",
            _CLAUDE_SETTINGS,
            "--strict-mcp-config",
            "--tools",
            "",
            "--permission-mode",
            "dontAsk",
            "--no-session-persistence",
        ],
    ),
}

_GEMINI_DENY = '[[rule]]\ntoolName = "*"\ndecision = "deny"\npriority = 999\n'

# What a CLI needs to reach its model provider, on top of the base allowlist of
# build_filtered_env().
_NETWORK_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "NODE_USE_SYSTEM_CA",
    "CURL_CA_BUNDLE",
)
_AWS_KEYS: tuple[str, ...] = (
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "AWS_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "AWS_CA_BUNDLE",
)
_GOOGLE_KEYS: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_PROJECT_ID",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_VERTEX_BASE_URL",
)
_COMMON_MODEL_KEYS: tuple[str, ...] = (
    *_GOOGLE_KEYS,
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_API_BASE",
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "AZURE_API_KEY",
    "AZURE_API_BASE",
    "AZURE_API_VERSION",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_ENDPOINT",
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "GROQ_API_KEY",
    "MISTRAL_API_KEY",
    "XAI_API_KEY",
    "OLLAMA_API_BASE",
    "OLLAMA_HOST",
)
_CLI_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "claude": (
        *_AWS_KEYS,
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_BETA",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_PROFILE",
        "ANTHROPIC_CONFIG_DIR",
        "ANTHROPIC_FEDERATION_RULE_ID",
        "ANTHROPIC_ORGANIZATION_ID",
        "ANTHROPIC_WORKSPACE_ID",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_BEDROCK_MANTLE_BASE_URL",
        "ANTHROPIC_BEDROCK_REGION_PREFIX",
        "ANTHROPIC_GOOGLE_CLOUD_BASE_URL",
        "ANTHROPIC_GOOGLE_CLOUD_PROJECT",
        "ANTHROPIC_GOOGLE_CLOUD_LOCATION",
        "ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID",
        "ANTHROPIC_VERTEX_BASE_URL",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "ANTHROPIC_FOUNDRY_API_KEY",
        "ANTHROPIC_FOUNDRY_AUTH_TOKEN",
        "ANTHROPIC_FOUNDRY_BASE_URL",
        "ANTHROPIC_FOUNDRY_RESOURCE",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_MANTLE",
        "CLAUDE_CODE_USE_ANTHROPIC_AWS",
        "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
        "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH",
        "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH",
        "CLAUDE_CODE_SKIP_MANTLE_AUTH",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
        "CLAUDE_CODE_SKIP_VERTEX_AUTH",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
        "CLAUDE_CODE_CLIENT_CERT",
        "CLAUDE_CODE_CLIENT_KEY",
        "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
        "CLOUD_ML_REGION",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ),
    "codex": (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_ORG_ID",
        "AZURE_OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "CODEX_CA_CERTIFICATE",
        "CODEX_HOME",
    ),
    "gemini": (*_GOOGLE_KEYS, "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA", "GEMINI_CLI_HOME"),
    "qwen": (
        *_GOOGLE_KEYS,
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "DASHSCOPE_API_KEY",
        "BAILIAN_CODING_PLAN_API_KEY",
        "QWEN_HOME",
    ),
    "aider": (*_COMMON_MODEL_KEYS, *_AWS_KEYS),
    "goose": (
        *_COMMON_MODEL_KEYS,
        *_AWS_KEYS,
        "GOOSE_PROVIDER",
        "GOOSE_DISABLE_KEYRING",
        "OPENAI_HOST",
        "DATABRICKS_HOST",
        "DATABRICKS_TOKEN",
    ),
}

# Families of names, one per model or per setting.
_CLI_ENV_PREFIXES: dict[str, tuple[str, ...]] = {
    "claude": ("ANTHROPIC_AWS_", "ANTHROPIC_DEFAULT_", "VERTEX_REGION_CLAUDE_"),
}

# Part of the base allowlist for coding agents, of no use for one answer.
_NOT_FOR_ONE_ANSWER: tuple[str, ...] = (
    "BERNSTEIN_HOOK_SECRET",
    "BERNSTEIN_AGENT_TOKEN",
    "CF_ACCESS_CLIENT_ID",
    "CF_ACCESS_CLIENT_SECRET",
    "SSH_AUTH_SOCK",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    "PYTHONPATH",
)


def _cli_env(provider: str) -> dict[str, str]:
    """Return the environment for one call of the CLI *provider*.

    Variables the operator names in ``BERNSTEIN_ALLOWED_API_KEY_ENVS`` (comma
    separated) are passed too, for providers configured under other names.
    """
    from bernstein.adapters.env_isolation import build_filtered_env

    declared = [n.strip() for n in os.environ.get("BERNSTEIN_ALLOWED_API_KEY_ENVS", "").split(",") if n.strip()]
    prefixes = _CLI_ENV_PREFIXES.get(provider, ())
    family = [name for name in os.environ if name.startswith(prefixes)]
    env = build_filtered_env([*_NETWORK_KEYS, *_CLI_ENV_KEYS.get(provider, _COMMON_MODEL_KEYS), *family, *declared])
    for name in _NOT_FOR_ONE_ANSWER:
        env.pop(name, None)
    # Set last, so that neither the parent environment nor a declared name turns
    # them back.
    if provider == "claude":
        env.update(_CLAUDE_ENV)
    if provider == "goose":
        env["GOOSE_MODE"] = "chat"
    return env


async def _end_process_tree(proc: _asyncio.subprocess.Process) -> None:
    """Kill *proc* and what it started, and wait a bounded time for it.

    A child of the CLI holds the output pipes, so killing only the CLI leaves the
    wait open for as long as that child runs.
    """
    from bernstein.core.config.platform_compat import kill_process_group

    kill_process_group(proc.pid, 9)
    with suppress(ProcessLookupError):
        proc.kill()
    # A child that left the process group can still hold the pipes.
    with suppress(TimeoutError):
        async with _asyncio.timeout(5):
            await proc.wait()


async def _call_cli_provider(prompt: str, model: str, provider: str) -> str:
    """Run the LLM call via a CLI subprocess.

    The CLI runs in an empty temporary directory, so it picks up no settings or
    instructions from the project on its own, with a filtered environment and the options
    listed at :data:`_CLI_FLAGS`. A CLI that is not listed there gets the
    directory and the environment only.

    Args:
        prompt: Full prompt string.
        model: Model name.
        provider: CLI provider name (binary or adapter).

    Returns:
        The text response.

    Raises:
        RuntimeError: If the CLI call fails.
    """
    import shlex

    from bernstein.core.config.platform_compat import process_group_popen_kwargs

    cli_binary = provider
    if provider in _CLI_FLAGS:
        prompt_flag, model_flag, extra = _CLI_FLAGS[provider]
    else:
        prompt_flag, model_flag, extra = "-p", "-m", []
        with suppress(Exception):
            from bernstein.adapters.registry import get_adapter

            get_adapter(provider)
            logger.debug("Using registered adapter '%s' as internal LLM CLI", provider)

    logger.debug("Calling %s CLI: model=%s", cli_binary, model)
    try:
        cmd: list[str] = [cli_binary]
        cmd.extend(shlex.split(prompt_flag))
        cmd.append(prompt)
        cmd.extend(shlex.split(model_flag))
        cmd.append(model)
        cmd.extend(extra)
        with tempfile.TemporaryDirectory(prefix="bernstein-llm-", ignore_cleanup_errors=True) as scratch:
            if provider == "gemini":
                policy = Path(scratch) / "deny-tools.toml"
                policy.write_text(_GEMINI_DENY, encoding="utf-8")
                cmd.extend(["--policy", str(policy)])
            proc = await _asyncio.create_subprocess_exec(
                *cmd,
                cwd=scratch,
                env=_cli_env(provider),
                stdin=_asyncio.subprocess.DEVNULL,
                stdout=_asyncio.subprocess.PIPE,
                stderr=_asyncio.subprocess.PIPE,
                **process_group_popen_kwargs(),
            )
            try:
                async with _asyncio.timeout(_CLI_TIMEOUT_SECONDS):
                    stdout_bytes, stderr_bytes = await proc.communicate()
            except BaseException:
                await _end_process_tree(proc)
                raise
        _stdout = stdout_bytes.decode() if stdout_bytes else ""
        _stderr = stderr_bytes.decode() if stderr_bytes else ""
        if proc.returncode != 0:
            raise RuntimeError(f"{cli_binary} CLI exited {proc.returncode}: {_stderr[:200]}")
        return _stdout.strip()
    except TimeoutError as exc:
        raise RuntimeError(f"{cli_binary} CLI timed out after {_CLI_TIMEOUT_SECONDS}s") from exc
    except FileNotFoundError as exc:
        raise RuntimeError(f"{cli_binary} CLI not found - install it first") from exc
    except RuntimeError:
        raise
    except Exception as exc:
        logger.error("%s CLI call failed: %s", cli_binary, exc)
        raise RuntimeError(f"{cli_binary} CLI call failed: {exc}") from exc


async def _call_api_provider(
    prompt: str,
    model: str,
    provider: str,
    *,
    max_tokens: int = 4000,
    temperature: float = 0.7,
) -> str:
    """Run the LLM call via the OpenAI-compatible API client.

    Args:
        prompt: Full prompt string.
        model: Model name.
        provider: API provider name.
        max_tokens: Maximum tokens in the response.
        temperature: Sampling temperature.

    Returns:
        The text response.

    Raises:
        RuntimeError: If the API call fails.
    """
    client = get_client(provider)
    logger.debug("Calling LLM API using provider=%s, model=%s", provider, model)

    try:
        response = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if not response.choices:
            return ""
        content = response.choices[0].message.content
        return content if content is not None else ""
    except Exception as exc:
        logger.error("Native LLM call failed provider=%s, error=%s", provider, exc)
        raise RuntimeError(f"Native LLM call failed: {exc}") from exc


async def call_llm(
    prompt: str,
    model: str,
    provider: str = "openrouter_free",
    *,
    max_tokens: int = 4000,
    temperature: float = 0.7,
) -> str:
    """Invoke the LLM cleanly via a native async client.

    Args:
        prompt: Full prompt string.
        model: Model name.
        provider: 'openrouter', 'openrouter_free', 'oxen', 'together', 'g4f', ...
        max_tokens: Maximum tokens in the response.
        temperature: Sampling temperature (0.0 = deterministic).

    Returns:
        The text response from the LLM.

    Raises:
        RuntimeError: If the API call fails.
    """
    from bernstein.core.orchestration.deterministic import get_active_store
    from bernstein.core.routing.outbound_coverage import (
        get_active_outbound_recorder,
        is_in_recorded_call,
    )

    _store = get_active_store()
    _recorder = get_active_outbound_recorder()
    if _recorder is not None and not is_in_recorded_call():
        try:
            _recorder.check_and_record(
                prompt=prompt,
                model=model,
                provider=provider,
                temperature=temperature,
                max_tokens=max_tokens,
                replay=bool(_store and _store.is_replay),
            )
        except Exception as _rec_exc:
            logger.debug("Outbound recorder error: %s", _rec_exc)

    if _store is not None and _store.is_replay:
        # ``get_replay`` raises ReplayMissError on a miss in strict mode
        # (the default), keeping replay hermetic - we never reach the live
        # provider below. In the opt-in non-strict mode it returns ``None``
        # and we log a warning before falling through to the live call.
        _replay = _store.get_replay(
            prompt,
            model,
            provider=provider,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if _replay is not None:
            logger.debug("DeterministicStore: replaying cached response for model=%s", model)
            return _replay
        logger.warning(
            "DeterministicStore: replay miss for model=%s provider=%s temperature=%s; "
            "falling through to live provider (non-strict mode)",
            model,
            provider,
            temperature,
        )

    # API-based providers go through the OpenAI-compatible client.
    if provider in API_PROVIDERS:
        result = await _call_api_provider(prompt, model, provider, max_tokens=max_tokens, temperature=temperature)
    else:
        result = await _call_cli_provider(prompt, model, provider)

    if _store is not None:
        _store.record(prompt, model, result, provider=provider, temperature=temperature, max_tokens=max_tokens)
    return result


async def tavily_search(query: str, max_results: int = 5) -> str:
    """Perform a web search using Tavily API.

    Args:
        query: Search query.
        max_results: Max results to return.

    Returns:
        Formatted markdown string of search results.
    """
    import httpx

    settings = LLMSettings()
    if not settings.tavily_api_key:
        logger.warning("Tavily API key missing. Cannot perform web search.")
        return ""

    logger.info("Performing Tavily web search for: %r", query)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": settings.tavily_api_key,
                    "query": query,
                    "max_results": max_results,
                    "search_depth": "basic",
                },
            )
            resp.raise_for_status()
            data = resp.json()

        results = data.get("results", [])
        if not results:
            return "(No relevant web results found.)"

        formatted: list[str] = []  # type: ignore[reportUnknownVariableType]
        for r in results:
            title = r.get("title", "Untitled")
            content = r.get("content", "")
            url = r.get("url", "")
            formatted.append(f"**{title}**\n{content}\nSource: {url}")  # type: ignore[reportUnknownMemberType]

        return "\n\n".join(formatted)

    except Exception as exc:
        logger.error("Tavily search failed: %s", exc)
        return f"(Web search failed: {exc})"


# ---------------------------------------------------------------------------
# API preconnect pool warming (T581)
# ---------------------------------------------------------------------------


async def preconnect_api(
    base_url: str,
    *,
    timeout: float = 10.0,
) -> bool:
    """Warm the HTTP connection pool with a HEAD request (T581).

    Fires a fire-and-forget HEAD request to *base_url* to establish the
    TCP connection before the first real API call.  Skips local/proxy
    providers (localhost, 127.x, 0.0.0.0).

    Args:
        base_url: API base URL to warm.
        timeout: Request timeout in seconds.

    Returns:
        True if the preconnect succeeded, False otherwise.
    """
    import urllib.parse

    from bernstein.core.security.url_allowlist import UrlSchemeError, ensure_http_url

    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or ""
    # Skip local/proxy providers
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.startswith("192.168."):
        logger.debug("Skipping preconnect for local provider: %s", base_url)
        return False

    try:
        # ``base_url`` is operator-supplied; require http(s).
        ensure_http_url(base_url, allow_http=True, source="routing.llm.preconnect")
    except UrlSchemeError as exc:
        logger.debug("API preconnect refused (bad scheme): %s - %s", base_url, exc)
        return False

    try:
        loop = _asyncio.get_event_loop()
        await loop.run_in_executor(
            None,
            # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
            lambda: _urllib_request.urlopen(
                _urllib_request.Request(base_url, method="HEAD"),
                timeout=timeout,
            ),
        )
        logger.debug("API preconnect succeeded: %s", base_url)
        return True
    except Exception as exc:
        logger.debug("API preconnect failed (non-fatal): %s - %s", base_url, exc)
        return False


# ---------------------------------------------------------------------------
# OAuth refresh on 401/403 errors (T568)
# ---------------------------------------------------------------------------


class LLMOAuthRefreshHandler:
    """Handles OAuth token refresh for LLM providers on 401/403 errors."""

    def __init__(self):
        self.refresh_callbacks: dict[str, Callable[[], str | None]] = {}
        self.last_refresh_attempt: dict[str, float] = {}
        self.refresh_cooldown = 60  # seconds between refresh attempts

    def register_provider_refresh(self, provider: str, refresh_callback: Callable[[], str | None]) -> None:
        """Register OAuth refresh callback for an LLM provider."""
        self.refresh_callbacks[provider] = refresh_callback
        logger.info("Registered OAuth refresh for LLM provider: %s", provider)

    def handle_llm_auth_error(self, provider: str, error_code: int, _error_message: str) -> bool:
        """Handle 401/403 errors from LLM providers."""
        if error_code not in (401, 403):
            return False

        current_time = time.time()
        last_attempt = self.last_refresh_attempt.get(provider, 0)

        # Check cooldown
        if current_time - last_attempt < self.refresh_cooldown:
            logger.debug("OAuth refresh cooldown active for LLM provider: %s", provider)
            return False

        refresh_callback = self.refresh_callbacks.get(provider)
        if not refresh_callback:
            logger.warning("No OAuth refresh registered for LLM provider: %s", provider)
            return False

        logger.info("Attempting OAuth refresh for LLM provider: %s", provider)
        self.last_refresh_attempt[provider] = current_time

        try:
            new_token = refresh_callback()
            if new_token:
                logger.info("OAuth refresh successful for LLM provider: %s", provider)
                return True
            else:
                logger.warning("OAuth refresh failed for %s: no token returned", provider)
                return False
        except Exception as e:
            logger.error("OAuth refresh error for %s: %s", provider, type(e).__name__)
            return False


# Global LLM OAuth refresh handler
_llm_oauth_handler = LLMOAuthRefreshHandler()


def handle_llm_auth_error(provider: str, error_code: int, error_message: str) -> bool:
    """Handle LLM provider authentication errors with OAuth refresh (T568)."""
    return _llm_oauth_handler.handle_llm_auth_error(provider, error_code, error_message)


def register_llm_oauth_refresh(provider: str, refresh_callback: Callable[[], str | None]) -> None:
    """Register OAuth refresh callback for an LLM provider."""
    _llm_oauth_handler.register_provider_refresh(provider, refresh_callback)


def retry_with_oauth_refresh(provider: str, error_code: int, retry_count: int) -> bool:
    """Determine if an LLM request should be retried after OAuth refresh."""
    if error_code not in (401, 403):
        return False

    if retry_count >= 2:  # Max 2 retries after refresh
        return False

    current_time = time.time()
    last_attempt = _llm_oauth_handler.last_refresh_attempt.get(provider, 0)

    # Only retry if we recently attempted a refresh
    return current_time - last_attempt < 30  # 30 seconds window
