"""Event-driven trigger manager - evaluates incoming events against user-defined rules.

The TriggerManager is the central coordinator for event-driven agent triggers.
It receives normalized TriggerEvents, matches them against trigger rules loaded
from .sdd/config/triggers.yaml, evaluates conditions (cooldown, dedup, rate
limits), and creates tasks on the task server.
"""

from __future__ import annotations

import contextlib
import datetime
import fnmatch
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

import yaml

from bernstein.core.defaults import TRIGGER
from bernstein.core.models import (
    TriggerConfig,
    TriggerEvent,
    TriggerFireRecord,
    TriggerTaskTemplate,
)
from bernstein.core.security.declaration_quarantine import DeclarationQuarantineEntry, declaration_id
from bernstein.core.security.redactor import redact_text

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.security.declaration_quarantine import DeclarationQuarantineStore
    from bernstein.core.task_store import TaskStore

_FIRE_LOG_FILENAME = "fire_log.jsonl"

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Safety defaults
# ---------------------------------------------------------------------------

_DEFAULT_MAX_TASKS_PER_MINUTE = TRIGGER.max_tasks_per_minute
_DEFAULT_MAX_TASKS_PER_TRIGGER_PER_HOUR = TRIGGER.max_tasks_per_trigger_per_hour
_DEFAULT_EXCLUDE_SENDERS: list[str] = ["bernstein[bot]", "github-actions[bot]"]
_DEFAULT_EXCLUDE_COMMIT_PATTERNS: list[str] = [r"\[bernstein\]"]

# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def _parse_task_template(raw: dict[str, Any]) -> TriggerTaskTemplate:
    """Parse the ``task`` section of a trigger config."""
    escalation: dict[int, dict[str, str]] = {}
    for k, v in raw.get("model_escalation", {}).items():
        escalation[int(k)] = dict(v)
    return TriggerTaskTemplate(
        title=raw.get("title", "Triggered task"),
        role=raw.get("role", "backend"),
        priority=int(raw.get("priority", 2)),
        scope=raw.get("scope", "small"),
        task_type=raw.get("task_type", "standard"),
        description_template=raw.get("description_template", ""),
        model=raw.get("model"),
        effort=raw.get("effort"),
        model_escalation=escalation,
    )


def load_trigger_configs(
    path: Path,
    *,
    quarantine_store: DeclarationQuarantineStore | None = None,
    quarantined_sources: dict[str | None, str] | None = None,
) -> list[TriggerConfig]:
    """Load trigger rules from a YAML config file.

    Args:
        path: Path to ``triggers.yaml``.
        quarantine_store: Persist named declaration failures in runtime callers.
        quarantined_sources: Collect enabled quarantined rules for direct task gating.

    Returns:
        List of parsed TriggerConfig objects.

    Raises:
        FileNotFoundError: If the config file does not exist.
        ValueError: If the config is malformed.
    """
    try:
        with path.open() as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise ValueError(f"Malformed trigger config: {exc}") from exc

    if not isinstance(data, dict) or "triggers" not in data:
        raise ValueError("Trigger config must have a top-level 'triggers' key")

    if not isinstance(data["triggers"], list):
        raise ValueError("Trigger config 'triggers' must be a list")

    origin = str(path.resolve())
    disabled = {entry.declaration_id for entry in quarantine_store.load()} if quarantine_store is not None else set()
    configs: list[TriggerConfig] = []
    for raw in data["triggers"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"]:
            logger.warning("Skipping trigger entry without a usable name")
            continue
        name = raw["name"]
        entry_id = declaration_id("routine", name, origin, None)
        source = raw.get("source")
        if entry_id in disabled:
            if quarantined_sources is not None and raw.get("enabled", True):
                quarantined_sources[source if isinstance(source, str) and source else None] = name
            continue
        # TriggerConfig.schedule is str | None, but YAML hands back whatever was
        # written: `schedule: 30` unquoted arrives as an int and used to be
        # carried in unchecked, making the declared type a fiction and deferring
        # the failure to croniter. Drop non-strings here so the dataclass tells
        # the truth. Syntax is still the evaluator's business - validating it
        # needs croniter, which is optional.
        schedule = raw.get("schedule")
        if source == "cron":
            if schedule is not None and not isinstance(schedule, str):
                logger.warning(
                    "Cron trigger %r has a %s schedule, not a string; it will never fire",
                    raw["name"],
                    type(schedule).__name__,
                )
                schedule = None
            elif not schedule:
                # The evaluator skips these on a falsy check every tick, silently.
                logger.warning("Cron trigger %r has no usable schedule and will never fire", raw["name"])
        try:
            if not isinstance(source, str) or not source:
                raise ValueError("source must be a non-empty string")
            config = TriggerConfig(
                name=name,
                source=source,
                enabled=raw.get("enabled", True),
                filters=dict(raw.get("filters", {})),
                conditions=dict(raw.get("conditions", {})),
                task=_parse_task_template(raw.get("task", {})),
                schedule=schedule,
            )
        except (AttributeError, OverflowError, TypeError, ValueError) as exc:
            reason, _ = redact_text(str(exc))
            logger.warning("Skipping trigger %r: %s", name, reason)
            if quarantine_store is not None:
                disabled.add(entry_id)
                if quarantined_sources is not None and raw.get("enabled", True):
                    quarantined_sources[source if isinstance(source, str) and source else None] = name
                try:
                    quarantine_store.record_failure(
                        DeclarationQuarantineEntry(
                            declaration_id=entry_id,
                            kind="routine",
                            source_name=name,
                            origin=origin,
                            skill_name=None,
                            reason=reason,
                            error_type=type(exc).__name__,
                            at=time.time(),
                        )
                    )
                except Exception:
                    logger.exception("Could not persist quarantine for trigger %r", name)
            continue
        configs.append(config)
    active = []
    for config in configs:
        if declaration_id("routine", config.name, origin, None) not in disabled:
            active.append(config)
        elif quarantined_sources is not None and config.enabled:
            quarantined_sources[config.source] = config.name
    return active


# ---------------------------------------------------------------------------
# Filter evaluation
# ---------------------------------------------------------------------------


def _glob_match(pattern: str, value: str) -> bool:
    """Match a value against a glob pattern supporting ``**``.

    ``**`` matches zero or more path segments.  This tries both the
    original pattern and a variant with ``**/`` collapsed so that e.g.
    ``src/**/*.py`` matches both ``src/app.py`` and ``src/sub/app.py``.
    """
    if fnmatch.fnmatch(value, pattern):
        return True
    if "**" in pattern:
        # Try with ** collapsed to match zero intermediate directories
        collapsed = pattern.replace("**/", "")
        if fnmatch.fnmatch(value, collapsed):
            return True
        # Also try PurePath.match for deeper paths
        from pathlib import PurePath

        if PurePath(value).match(pattern):
            return True
    return False


def _glob_match_any(patterns: list[str], values: list[str]) -> bool:
    """Return True if any value matches any glob pattern."""
    return any(_glob_match(p, v) for p in patterns for v in values)


def _str_list_filter(filters: dict[str, Any], key: str, default: list[str] | None = None) -> list[str]:
    """Return a validated ``list[str]`` filter entry or raise ``ValueError``."""
    raw = filters.get(key, default if default is not None else [])
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"Trigger filter {key!r} must be a list of strings")
    return raw


def _matches_source_filter(
    event: TriggerEvent,
    trigger: TriggerConfig,
    *,
    include_default_exclusions: bool = True,
) -> bool:
    """Evaluate source-specific scope filters without sender exclusion."""
    if trigger.source == "github_push":
        return _matches_github_push(
            event,
            trigger,
            include_default_exclusions=include_default_exclusions,
        )
    _SOURCE_MATCHERS: dict[str, Callable[[TriggerEvent, TriggerConfig], bool]] = {
        "github_workflow_run": _matches_github_workflow_run,
        "gitlab_webhook": _matches_gitlab_webhook,
        "slack": _matches_slack,
        "file_watch": _matches_file_watch,
        "webhook": _matches_webhook,
    }
    matcher = _SOURCE_MATCHERS.get(trigger.source)
    if matcher is not None:
        return matcher(event, trigger)
    return True


def _matches_filter(
    event: TriggerEvent,
    trigger: TriggerConfig,
    *,
    include_default_exclusions: bool = True,
) -> bool:
    """Evaluate whether a TriggerEvent passes a trigger's filters."""
    filters = trigger.filters

    # Sender exclusion (applies to all sources)
    configured_excluded = _str_list_filter(filters, "exclude_senders")
    exclude_senders = (
        configured_excluded + _DEFAULT_EXCLUDE_SENDERS if include_default_exclusions else configured_excluded
    )
    if event.sender and event.sender in exclude_senders:
        logger.debug("Trigger %s: sender %r excluded", trigger.name, event.sender)
        return False

    return _matches_source_filter(
        event,
        trigger,
        include_default_exclusions=include_default_exclusions,
    )


def _exclude_all_paths(changed_files: frozenset[str], exclude_paths: list[str]) -> bool:
    """Return True when every changed file matches an exclude pattern."""
    from pathlib import PurePath

    remaining = [f for f in changed_files if not any(PurePath(f).match(p) for p in exclude_paths)]
    return not remaining


def _matches_github_push(
    event: TriggerEvent,
    trigger: TriggerConfig,
    *,
    include_default_exclusions: bool = True,
) -> bool:
    """Filter logic for github_push triggers."""
    filters = trigger.filters
    branches = _str_list_filter(filters, "branches")
    if branches and event.branch not in branches:
        return False
    paths = _str_list_filter(filters, "paths")
    if paths and not _glob_match_any(paths, list(event.changed_files)):
        return False
    exclude_paths = _str_list_filter(filters, "exclude_paths")
    if exclude_paths and event.changed_files and _exclude_all_paths(event.changed_files, exclude_paths):
        return False
    default_patterns = _DEFAULT_EXCLUDE_COMMIT_PATTERNS if include_default_exclusions else []
    exclude_commit_patterns = _str_list_filter(filters, "exclude_commit_patterns", default=default_patterns)
    if event.message:
        for pattern in exclude_commit_patterns:
            if re.search(pattern, event.message):
                logger.debug("Trigger %s: commit message matches exclude pattern %r", trigger.name, pattern)
                return False
    return True


def _matches_github_workflow_run(event: TriggerEvent, trigger: TriggerConfig) -> bool:
    """Filter logic for github_workflow_run triggers."""
    filters = trigger.filters
    conclusion = filters.get("conclusion")
    if conclusion is not None and not isinstance(conclusion, str):
        raise ValueError("Trigger filter 'conclusion' must be a string")
    if conclusion and event.metadata.get("conclusion") != conclusion:
        return False
    workflow_names = _str_list_filter(filters, "workflow_names")
    if workflow_names and event.metadata.get("workflow_name") not in workflow_names:
        return False
    exclude_workflow_names = _str_list_filter(filters, "exclude_workflow_names")
    return event.metadata.get("workflow_name") not in exclude_workflow_names


_SLACK_MENTION_RE = re.compile(r"<@[UW][A-Z0-9]+(?:\|[^>]*)?>")


def _has_slack_mention(event: TriggerEvent) -> bool:
    """Return True if *event* mentions the configured Slack bot or ``@bernstein``."""
    message = event.message or ""
    if not message:
        return False
    if "@bernstein" in message:
        return True
    bot_user_id = event.metadata.get("bot_user_id")
    if isinstance(bot_user_id, str) and bot_user_id:
        return f"<@{bot_user_id}>" in message
    return bool(_SLACK_MENTION_RE.search(message))


def _matches_slack(event: TriggerEvent, trigger: TriggerConfig) -> bool:
    """Filter logic for slack triggers."""
    filters = trigger.filters
    channels = _str_list_filter(filters, "channels")
    if channels and event.metadata.get("channel") not in channels:
        return False
    if filters.get("mention_required") and not _has_slack_mention(event):
        return False
    msg_pattern = filters.get("message_pattern")
    if msg_pattern is not None and not isinstance(msg_pattern, str):
        raise ValueError("Trigger filter 'message_pattern' must be a string")
    return not (msg_pattern and event.message and not re.search(msg_pattern, event.message))


def _matches_file_watch(event: TriggerEvent, trigger: TriggerConfig) -> bool:
    """Filter logic for file_watch triggers."""
    filters = trigger.filters
    patterns = _str_list_filter(filters, "patterns")
    if patterns and not _glob_match_any(patterns, list(event.changed_files)):
        return False
    exclude_patterns = _str_list_filter(filters, "exclude_patterns")
    if exclude_patterns and event.changed_files and _exclude_all_paths(event.changed_files, exclude_patterns):
        return False
    allowed_events = _str_list_filter(filters, "events")
    return not (allowed_events and event.metadata.get("event_type") not in allowed_events)


def _matches_gitlab_webhook(event: TriggerEvent, trigger: TriggerConfig) -> bool:
    event_types = _str_list_filter(trigger.filters, "events")
    if event_types and event.metadata.get("event_type") not in event_types:
        return False
    branches = _str_list_filter(trigger.filters, "branches")
    return not branches or _glob_match_any(branches, [event.branch])


def _matches_webhook(event: TriggerEvent, trigger: TriggerConfig) -> bool:
    """Filter logic for webhook triggers."""
    filters = trigger.filters
    path_filter = filters.get("path")
    if path_filter and not _glob_match_any([path_filter], [event.metadata.get("request_path", "")]):
        return False
    method_filter = filters.get("method")
    if method_filter and event.metadata.get("request_method") != method_filter:
        return False
    header_filters: dict[str, str] = filters.get("headers", {})
    if event.metadata.get("webhook_headers_unverified"):
        return True
    request_headers: dict[str, str] = event.metadata.get("request_headers", {})
    return all(request_headers.get(key, "") == expected for key, expected in header_filters.items())


# ---------------------------------------------------------------------------
# Dedup key computation
# ---------------------------------------------------------------------------


def compute_dedup_key(trigger_name: str, event: TriggerEvent) -> str:
    """Compute a deduplication key for a trigger + event pair."""
    # Use SHA-256 of (trigger_name + source + branch/channel/path + sha/timestamp_bucket)
    parts = [trigger_name, event.source]
    if event.branch:
        parts.append(event.branch)
    if event.sha:
        parts.append(event.sha)
    if event.metadata.get("channel"):
        parts.append(event.metadata["channel"])
    if event.metadata.get("request_path"):
        parts.append(event.metadata["request_path"])
    if event.source == "gitlab_webhook" and event.metadata.get("delivery_identity"):
        parts.append(event.metadata["delivery_identity"])
    if event.source == "slack":
        tenant_scope = event.metadata.get("cooldown_scope") or event.metadata.get("tenant_id")
        if isinstance(tenant_scope, str) and tenant_scope:
            parts.append(tenant_scope)
        team_id = event.metadata.get("team_id")
        if isinstance(team_id, str) and team_id:
            parts.append(team_id)
        event_id = event.metadata.get("event_id")
        slack_ts = event.metadata.get("slack_ts")
        if isinstance(event_id, str) and event_id:
            parts.append(f"event_id:{event_id}")
        elif isinstance(slack_ts, str) and slack_ts:
            parts.append(f"ts:{slack_ts}")
    if event.source == "github_workflow_run":
        tenant_scope = event.metadata.get("cooldown_scope") or event.metadata.get("tenant_id")
        if isinstance(tenant_scope, str) and tenant_scope:
            parts.append(tenant_scope)
        if event.repo:
            parts.append(event.repo)
        run_id = event.metadata.get("workflow_run_id")
        if isinstance(run_id, (int, str)) and not isinstance(run_id, bool) and str(run_id):
            parts.append(f"run:{run_id}")
            run_attempt = event.metadata.get("run_attempt")
            attempt_str = (
                str(run_attempt)
                if isinstance(run_attempt, (int, str)) and not isinstance(run_attempt, bool) and str(run_attempt)
                else "1"
            )
            parts.append(f"attempt:{attempt_str}")
        else:
            workflow_name = event.metadata.get("workflow_name")
            if isinstance(workflow_name, str) and workflow_name:
                parts.append(f"workflow:{workflow_name}")
    # For sources without a unique key (cron, file_watch), use a 60s bucket
    if event.source in ("cron", "file_watch"):
        bucket = str(int(event.timestamp) // 60)
        parts.append(bucket)
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Template rendering
# ---------------------------------------------------------------------------


def _infer_role_from_files(files: list[str]) -> str:
    """Infer task role from changed file paths."""
    for f in files:
        if f.startswith(("tests/", "test_")):
            return "qa"
        if f.startswith(("docs/", "README")):
            return "docs"
    return "backend"


def _build_template_variables(trigger: TriggerConfig, event: TriggerEvent) -> dict[str, str]:
    """Build template variable map from trigger config and event data."""
    sha_short = event.sha[:8] if event.sha else ""
    message_preview = (event.message or "")[:60]
    return {
        "branch": event.branch or "",
        "sha": event.sha or "",
        "sha_short": sha_short,
        "sender": event.sender or "",
        "repo": event.repo or "",
        "changed_files": "\n".join(event.changed_files) if event.changed_files else "",
        "changed_count": str(len(event.changed_files)),
        "commit_messages": event.message or "",
        "workflow_name": event.metadata.get("workflow_name", ""),
        "message_text": event.message or "",
        "message_preview": message_preview,
        "channel": event.metadata.get("channel", ""),
        "environment": event.metadata.get("environment", ""),
        "date": time.strftime("%Y-%m-%d"),
        "trigger_name": trigger.name,
    }


def _interpolate_template(text: str, variables: dict[str, str]) -> str:
    """Replace {key} placeholders in text with variable values."""
    result = text
    for key, value in variables.items():
        result = result.replace(f"{{{key}}}", value)
    return result


def render_task_payload(
    trigger: TriggerConfig,
    event: TriggerEvent,
    dedup_key: str,
    retry_count: int = 0,
) -> dict[str, Any]:
    """Render a task creation payload from a trigger template + event.

    Args:
        trigger: The trigger config with task template.
        event: The normalized event.
        dedup_key: Dedup key for audit trail.
        retry_count: Number of prior retries (for model escalation).

    Returns:
        Dict matching ``TaskCreate`` fields.
    """
    template = trigger.task
    variables = _build_template_variables(trigger, event)

    role = template.role
    if role == "auto":
        role = _infer_role_from_files(list(event.changed_files))

    # Model escalation for CI fix triggers
    model = template.model
    effort = template.effort
    if template.model_escalation and retry_count in template.model_escalation:
        esc = template.model_escalation[retry_count]
        model = esc.get("model", model)
        effort = esc.get("effort", effort)

    title = _interpolate_template(template.title, variables)[:120]
    description = _interpolate_template(template.description_template, variables)
    description += f"\n\n<!-- trigger: {trigger.name} source: {event.source} dedup: {dedup_key} -->"

    payload: dict[str, Any] = {
        "title": title,
        "description": description,
        "role": role,
        "priority": template.priority,
        "scope": template.scope,
        "task_type": template.task_type,
    }
    if model:
        payload["model"] = model
    if effort:
        payload["effort"] = effort
    if event.metadata:
        payload["metadata"] = dict(event.metadata)

    return payload


@dataclass(frozen=True)
class TriggerGateResult:
    """Outcome of :meth:`TriggerManager.gate_direct_task` for one event.

    ``trigger_name`` is ``None`` when no enabled trigger configured for the
    event's source has filters matching it - the transparent pass-through
    case, covering both "no ``triggers.yaml``" and "no rule targets this
    event". Callers proceed exactly as they did before this gate existed.

    When a trigger did match, ``suppressed`` says whether the caller should
    skip creating its task. When it is not suppressed, the caller must create
    the task and then call :meth:`TriggerManager.record_fire` with
    ``dedup_key`` so later cooldown/dedup checks see this fire.
    ``dedup_expires_at`` identifies the particular reservation, so a reused
    key cannot be confirmed by an outcome from an expired reservation.
    """

    trigger_name: str | None
    suppressed: bool
    reason: str | None
    dedup_key: str | None
    dedup_expires_at: float | None = None


# ---------------------------------------------------------------------------
# TriggerManager
# ---------------------------------------------------------------------------


class TriggerManager:
    """Central coordinator for event-driven triggers.

    Loads trigger rules from ``.sdd/config/triggers.yaml``, evaluates incoming
    events against those rules, enforces conditions (cooldown, dedup, rate
    limits), and creates tasks.
    """

    def __init__(
        self,
        sdd_dir: Path,
        store: TaskStore | None = None,
        *,
        quarantine_store: DeclarationQuarantineStore | None = None,
    ) -> None:
        self._sdd_dir = sdd_dir
        self._store = store
        self._config_path = sdd_dir / "config" / "triggers.yaml"
        self._runtime_dir = sdd_dir / "runtime" / "triggers"
        self._runtime_dir.mkdir(parents=True, exist_ok=True)

        self._configs: list[TriggerConfig] = []
        self._config_mtime: float = 0.0
        self._quarantine_store = quarantine_store
        self._quarantine_mtime: int | None = None
        self._quarantined_sources: dict[str | None, str] = {}
        self._config_unreadable = False

        # In-memory rate limiter: list of fire timestamps in the last 60s
        self._fire_timestamps: list[float] = []
        self._max_tasks_per_minute = _DEFAULT_MAX_TASKS_PER_MINUTE

        # Dedup cache: {dedup_key: expiry_timestamp}
        self._dedup_cache: dict[str, float] = {}
        # Serialises this process's claims; the flock in _dedup_lock covers the
        # rest. `flock` attaches to an open file description, so two threads
        # opening the lock file separately would not exclude each other.
        self._dedup_guard = threading.Lock()

        # Cron state: {trigger_name: last_fire_minute}
        self._cron_state: dict[str, str] = {}
        # Set when _cron_state has changes that are not on disk yet, so a
        # dropped write is retried on the next pass rather than waiting for
        # the next fire (the same-minute dedup skips before the write).
        self._cron_state_dirty = False

        # Load persisted state
        self._load_dedup_cache()
        self._load_cron_state()

        # Try loading config (graceful if missing)
        self._try_reload_config()

    # -- Config loading & hot-reload ----------------------------------------

    def _try_reload_config(self) -> None:
        """Load or hot-reload trigger configs if the file changed."""
        try:
            try:
                mtime = self._config_path.stat().st_mtime
            except (FileNotFoundError, NotADirectoryError):
                self._configs = []
                self._quarantined_sources.clear()
                self._config_unreadable = False
                self._config_mtime = 0.0
                return
            quarantine_mtime = None
            if self._quarantine_store is not None:
                with contextlib.suppress(FileNotFoundError):
                    quarantine_mtime = self._quarantine_store.path.stat().st_mtime_ns
            if self._config_unreadable or mtime != self._config_mtime or quarantine_mtime != self._quarantine_mtime:
                quarantined_sources: dict[str | None, str] = {}
                configs = load_trigger_configs(
                    self._config_path, quarantine_store=self._quarantine_store, quarantined_sources=quarantined_sources
                )
                # Read global defaults
                with self._config_path.open() as f:
                    data = yaml.safe_load(f)
                defaults = data.get("defaults", {}) if isinstance(data, dict) else {}
                if not isinstance(defaults, dict):
                    raise ValueError("Trigger config 'defaults' must be a mapping")
                self._max_tasks_per_minute = int(defaults.get("max_tasks_per_minute", _DEFAULT_MAX_TASKS_PER_MINUTE))
                self._configs = configs
                self._quarantined_sources = quarantined_sources
                self._config_unreadable = False
                self._config_mtime = mtime
                self._quarantine_mtime = quarantine_mtime
                logger.info("Loaded %d trigger configs from %s", len(self._configs), self._config_path)
        except (OSError, OverflowError, TypeError, ValueError, yaml.YAMLError) as exc:
            reason, _ = redact_text(str(exc))
            logger.error("Failed to load trigger config: %s", reason)
            self._configs = []
            self._config_unreadable = self._quarantine_store is not None

    @property
    def configs(self) -> list[TriggerConfig]:
        """Return current trigger configs, hot-reloading if file changed."""
        self._try_reload_config()
        return self._configs

    @property
    def is_disabled(self) -> bool:
        """Check if the trigger system is disabled (marker file present)."""
        return (self._runtime_dir / "disabled").exists()

    def disable(self, reason: str) -> None:
        """Disable the trigger system by writing a marker file."""
        (self._runtime_dir / "disabled").write_text(reason)
        logger.error("Trigger system disabled: %s", reason)

    def enable(self) -> None:
        """Re-enable the trigger system by removing the marker file."""
        marker = self._runtime_dir / "disabled"
        if marker.exists():
            marker.unlink()
            logger.info("Trigger system re-enabled")

    # -- Dedup cache --------------------------------------------------------

    def _load_dedup_cache(self) -> None:
        path = self._runtime_dir / "dedup_cache.json"
        if path.exists():
            try:
                with path.open() as f:
                    self._dedup_cache = json.load(f)
            except (json.JSONDecodeError, OSError):
                logger.warning("Corrupt dedup cache, treating as empty")
                self._dedup_cache = {}

    def _save_dedup_cache(self) -> None:
        # Prune expired entries
        now = time.time()
        self._dedup_cache = {k: v for k, v in self._dedup_cache.items() if v > now}
        path = self._runtime_dir / "dedup_cache.json"
        # Scratch sibling + rename, for the reason _save_cron_state gives: "w"
        # truncates before the content lands, and _load_dedup_cache reads a
        # corrupt file as EMPTY - so an interrupted write does not lose one
        # reservation, it releases every one of them at once.
        fd, tmp_name = tempfile.mkstemp(dir=self._runtime_dir, prefix="dedup_cache.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self._dedup_cache, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name)

    @contextlib.contextmanager
    def _dedup_lock(self) -> Iterator[None]:
        """Hold the dedup ledger exclusively across read-decide-write.

        Blocking ``flock(LOCK_EX)`` on a lock file beside the cache, matching
        the idiom the trigger-source bridge already uses for the same problem:
        a waiter waits rather than polling, so a contended claim is delayed and
        never dropped. Falls back to a no-op where ``fcntl`` is unavailable
        (Windows), where the process-wide lock remains the only ordering -
        exactly as the bridge's decision lock degrades.
        """
        with self._dedup_guard:
            if fcntl is None:  # pragma: no cover - Windows path
                yield
                return
            path = self._runtime_dir / "dedup_cache.lock"
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _check_dedup(self, dedup_key: str) -> bool:
        """Return True if the key is a duplicate (should be skipped).

        An ADVISORY read of the in-memory cache, kept because it is free and it
        skips work early. It is not the decision: two callers can both pass it,
        which is what :meth:`claim_dedup` exists to settle.
        """
        expiry = self._dedup_cache.get(dedup_key)
        return bool(expiry is not None and expiry > time.time())

    def _record_dedup(self, dedup_key: str, ttl_s: int) -> None:
        """Reserve ``dedup_key`` unconditionally. Prefer :meth:`claim_dedup`."""
        with self._dedup_lock():
            self._load_dedup_cache()
            self._dedup_cache[dedup_key] = time.time() + ttl_s
            self._save_dedup_cache()

    def claim_dedup(self, dedup_key: str, ttl_s: int) -> bool:
        """Reserve ``dedup_key`` for ``ttl_s`` seconds; False if already held.

        The check and the write are ONE section against every other thread and
        every other process. Before this they were two: ``_check_dedup`` read a
        dict loaded at construction and ``_record_dedup`` rewrote the file
        wholesale, so two ticks - or two processes under the schedule
        supervisor - could both pass the check on the same event id before
        either wrote it back, and both proceeded. That is one action per
        delivery rather than one per event id, which is the whole point of a
        dedup ledger.

        The cache is re-read from disk inside the lock: this process's copy was
        loaded at construction and says nothing about what another process
        claimed since.
        """
        return self._claim_dedup_reservation(dedup_key, ttl_s)[0]

    def _claim_dedup_reservation(self, dedup_key: str, ttl_s: int) -> tuple[bool, float]:
        """Return the claim decision and its reservation expiry under one lock."""
        with self._dedup_lock():
            self._load_dedup_cache()
            expiry = self._dedup_cache.get(dedup_key)
            if expiry is not None and expiry > time.time():
                return False, expiry
            expiry = time.time() + ttl_s
            self._dedup_cache[dedup_key] = expiry
            self._save_dedup_cache()
            return True, expiry

    def release_dedup_reservation(self, dedup_key: str, expected_expiry: float) -> bool:
        """Release *dedup_key* only when the ledger still holds *expected_expiry*."""
        with self._dedup_lock():
            self._load_dedup_cache()
            if self._dedup_cache.get(dedup_key) != expected_expiry:
                return False
            del self._dedup_cache[dedup_key]
            self._save_dedup_cache()
            return True

    # -- Cron state ---------------------------------------------------------

    def _load_cron_state(self) -> None:
        path = self._runtime_dir / "cron_state.json"
        if path.exists():
            try:
                with path.open() as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                logger.warning("Corrupt cron state, treating as empty")
                self._cron_state = {}
                return
            # Valid JSON of the wrong shape decodes cleanly, so the guard above
            # does not fire and .items()/.get() would raise out of __init__ -
            # taking down every command that builds a TriggerManager. Keep the
            # entries that parse: discarding the whole map re-fires every
            # trigger already recorded for this minute.
            if not isinstance(data, dict):
                logger.warning("Cron state is not an object, treating as empty")
                self._cron_state = {}
                return
            state: dict[str, str] = {}
            for key, value in data.items():
                minute = value.get("last_fire_minute", "") if isinstance(value, dict) else None
                if not isinstance(key, str) or not isinstance(minute, str):
                    logger.warning("Dropping unreadable cron state entry %r", key)
                    continue
                state[key] = minute
            self._cron_state = state

    def _save_cron_state(self) -> None:
        path = self._runtime_dir / "cron_state.json"
        data = {k: {"last_fire_minute": v, "last_fired": time.time()} for k, v in self._cron_state.items()}
        # Write to a scratch sibling and rename over the target. Opening the
        # real file "w" truncates it before the content lands, and
        # _load_cron_state reads a corrupt file as empty state - so an
        # interrupted write did not lose one entry, it replayed every cron
        # trigger on the next start.
        #
        # mkstemp rather than a fixed ".tmp" name: the name is unique per
        # writer, so two managers on one runtime dir cannot interleave inside
        # a single scratch file, and it is created O_EXCL at 0o600, so an
        # existing path cannot capture the write and the mode carries over to
        # cron_state.json through the rename.
        fd, tmp_name = tempfile.mkstemp(dir=self._runtime_dir, prefix="cron_state.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name)

    # -- Fire log -----------------------------------------------------------

    def _record_fire(self, record: TriggerFireRecord, *, dedup_expires_at: float | None = None) -> None:
        """Append a fire record to the fire log."""
        path = self._runtime_dir / _FIRE_LOG_FILENAME
        entry = asdict(record)
        if record.cooldown_scope is None:
            entry.pop("cooldown_scope")
        if dedup_expires_at is not None:
            entry["dedup_expires_at"] = dedup_expires_at
        with path.open("a") as f:
            f.write(json.dumps(entry) + "\n")

    def _last_fire_time(self, trigger_name: str, *, scope: str | None = None, strict: bool = False) -> float | None:
        """Return the most recent PRODUCTIVE fire timestamp for a trigger, or None.

        The cooldown clock is driven from this, and a fire that produced nothing
        deliberately does not move it (issue #5113). A routine that runs on an
        empty repository, finds no work and then suppresses itself for the next
        cooldown window is reporting "quiet" and "not checking" as the same
        thing, which is exactly the state an operator cannot afford to
        misread.

        ``produced`` missing means ``True``: records written before the field
        existed were all real fires that created a task.
        """
        path = self._runtime_dir / _FIRE_LOG_FILENAME
        last: float | None = None
        try:
            for line in path.read_text().strip().split("\n"):
                if not line:
                    continue
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    if strict:
                        raise ValueError("Invalid trigger history row")
                    continue
                if (
                    entry.get("trigger_name") == trigger_name
                    and entry.get("produced", True)
                    and (scope is None or entry.get("cooldown_scope") == scope)
                ):
                    last = entry.get("fired_at")
                    if strict and (
                        not isinstance(last, (int, float)) or isinstance(last, bool) or not math.isfinite(last)
                    ):
                        raise ValueError("Invalid trigger history timestamp")
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, OSError):
            if strict:
                raise
            logger.warning("Error reading fire log")
        return last

    def get_fire_history(self, limit: int | None = 50) -> list[dict[str, Any]]:
        """Return the most recent fire log entries."""
        path = self._runtime_dir / _FIRE_LOG_FILENAME
        if not path.exists():
            return []
        entries: list[dict[str, Any]] = []
        try:
            for line in path.read_text().strip().split("\n"):
                if not line:
                    continue
                entries.append(json.loads(line))
        except (json.JSONDecodeError, OSError):
            return []
        return entries if limit is None else entries[-limit:]

    # -- Rate limiting ------------------------------------------------------

    def _check_rate_limit(self) -> bool:
        """Return True if global rate limit is exceeded."""
        now = time.time()
        cutoff = now - 60.0
        self._fire_timestamps = [t for t in self._fire_timestamps if t > cutoff]
        return len(self._fire_timestamps) >= self._max_tasks_per_minute

    def _record_rate(self) -> None:
        self._fire_timestamps.append(time.time())

    # -- Condition evaluation -----------------------------------------------

    def _check_conditions(self, trigger: TriggerConfig, event: TriggerEvent) -> str | None:
        """Check trigger conditions. Returns suppression reason or None if all pass."""
        conditions = trigger.conditions
        if (
            event.source == "webhook"
            and event.metadata.get("webhook_headers_unverified")
            and trigger.filters.get("headers")
        ):
            return "header filters require authenticated headers"

        scope = (
            event.metadata.get("cooldown_scope")
            if event.source in {"gitlab_webhook", "webhook", "slack", "github_workflow_run"}
            else None
        )
        reason = self._check_cooldown(
            trigger.name, conditions, scope=scope, strict=bool(event.metadata.get("webhook_headers_unverified"))
        )
        if reason:
            return reason

        reason = self._check_min_commits(conditions, event)
        if reason:
            return reason

        reason = self._check_max_retries(conditions, trigger)
        if reason:
            return reason

        reason = self._check_skip_if_active(conditions, trigger)
        if reason:
            return reason

        return None

    def _check_cooldown(
        self, trigger_name: str, conditions: dict[str, Any], *, scope: str | None = None, strict: bool = False
    ) -> str | None:
        """Return suppression reason if cooldown has not elapsed."""
        cooldown_s = conditions.get("cooldown_s", 0)
        if type(cooldown_s) not in (int, float) or not math.isfinite(cooldown_s):
            raise ValueError("Invalid webhook cooldown")
        if cooldown_s <= 0:
            return None
        last = self._last_fire_time(trigger_name, scope=scope, strict=strict)
        if last is not None and (time.time() - last) < cooldown_s:
            return f"cooldown (last fired {int(time.time() - last)}s ago, cooldown={cooldown_s}s)"
        return None

    @staticmethod
    def _check_min_commits(conditions: dict[str, Any], event: TriggerEvent) -> str | None:
        """Return suppression reason if too few commits in the push."""
        min_commits = conditions.get("min_commits")
        if min_commits is None:
            return None
        if type(min_commits) is not int:
            raise ValueError("Invalid trigger min_commits")
        commits = event.raw_payload.get("commits", [])
        if len(commits) < min_commits:
            return f"min_commits ({len(commits)} < {min_commits})"
        return None

    def _check_max_retries(self, conditions: dict[str, Any], trigger: TriggerConfig) -> str | None:
        """Return suppression reason if retry limit reached."""
        max_retries = conditions.get("max_retries")
        if max_retries is None:
            return None
        if type(max_retries) is not int:
            raise ValueError("Invalid trigger max_retries")
        if self._store is None:
            return None
        from bernstein.core.models import TaskStatus

        active_statuses = {TaskStatus.OPEN, TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS, TaskStatus.FAILED}
        tasks = self._store.list_tasks()
        title_prefix = trigger.task.title.split("{")[0] if "{" in trigger.task.title else trigger.task.title
        existing = sum(1 for t in tasks if t.title.startswith(title_prefix) and t.status in active_statuses)
        if existing >= max_retries:
            return f"max_retries ({existing}/{max_retries})"
        return None

    def _check_skip_if_active(self, conditions: dict[str, Any], trigger: TriggerConfig) -> str | None:
        """Return suppression reason if a previous task from this trigger is active."""
        if not conditions.get("skip_if_active") or self._store is None:
            return None
        from bernstein.core.models import TaskStatus

        active_statuses = {TaskStatus.OPEN, TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS}
        tasks = self._store.list_tasks()
        active = any(
            t for t in tasks if f"<!-- trigger: {trigger.name}" in t.description and t.status in active_statuses
        )
        if active:
            return "skip_if_active (previous task still active)"
        return None

    # -- Main evaluate pipeline ---------------------------------------------

    def evaluate(
        self,
        event: TriggerEvent,
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Evaluate an event against all trigger rules.

        This is the main entry point. It runs the full pipeline:
        match → conditions → dedup → render.

        Args:
            event: Normalized trigger event.

        Returns:
            Tuple of (list of TaskCreate payloads, dict of suppressed trigger names → reasons).
        """
        if self.is_disabled:
            return [], {"__system__": "trigger_system_disabled"}

        self._try_reload_config()
        task_payloads: list[dict[str, Any]] = []
        suppressed: dict[str, str] = {}

        # Global rate limit check
        if self._check_rate_limit():
            self.disable(f"Global rate limit exceeded ({self._max_tasks_per_minute} tasks/min)")
            return [], {"__system__": "rate_limit_exceeded"}

        for trigger in self._configs:
            result = self._evaluate_single_trigger(trigger, event, suppressed)
            if result is not None:
                task_payloads.append(result)

        return task_payloads, suppressed

    def _evaluate_single_trigger(
        self,
        trigger: Any,
        event: TriggerEvent,
        suppressed: dict[str, str],
    ) -> dict[str, Any] | None:
        """Evaluate one trigger against an event.

        Returns a task payload dict if the trigger fires, or None if suppressed.
        Records suppression reason in *suppressed* when applicable.
        """
        if not trigger.enabled:
            suppressed[trigger.name] = "disabled"
            return None

        if trigger.source != event.source:
            return None

        if not _matches_filter(event, trigger):
            suppressed[trigger.name] = "no_filter_match"
            return None

        reason = self._check_conditions(trigger, event)
        if reason:
            suppressed[trigger.name] = reason
            logger.info("Trigger %s suppressed by %s", trigger.name, reason)
            return None

        dedup_key = compute_dedup_key(trigger.name, event)
        if self._check_dedup(dedup_key):
            suppressed[trigger.name] = "deduplicated"
            logger.info("Trigger %s deduplicated (key=%s)", trigger.name, dedup_key)
            return None

        retry_count = self._compute_retry_count(trigger)

        try:
            payload = render_task_payload(trigger, event, dedup_key, retry_count)
        except Exception as exc:
            logger.error("Template render error for trigger %s: %s", trigger.name, exc)
            suppressed[trigger.name] = f"template_error: {exc}"
            return None

        cooldown_s = trigger.conditions.get("cooldown_s", 300)
        # The authoritative decision, taken here rather than at the advisory
        # check above: another tick may have claimed this event id in between,
        # and the render must not have burned the reservation if it failed.
        if not self.claim_dedup(dedup_key, max(cooldown_s, 300)):
            suppressed[trigger.name] = "deduplicated"
            logger.info("Trigger %s lost the dedup race (key=%s)", trigger.name, dedup_key)
            return None
        self._record_rate()
        logger.info("Trigger %s fired for %s event", trigger.name, event.source)
        return payload

    def _compute_retry_count(self, trigger: Any) -> int:
        """Compute the retry count for model escalation."""
        if not trigger.conditions.get("max_retries") or not self._store:
            return 0
        from bernstein.core.models import TaskStatus

        active_statuses = {TaskStatus.OPEN, TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS, TaskStatus.FAILED}
        tasks = self._store.list_tasks()
        title_prefix = trigger.task.title.split("{")[0] if "{" in trigger.task.title else trigger.task.title
        return sum(1 for t in tasks if t.title.startswith(title_prefix) and t.status in active_statuses)

    def record_fire(
        self,
        trigger_name: str,
        source: str,
        task_id: str,
        dedup_key: str,
        summary: str,
        *,
        produced: bool = True,
        cooldown_scope: str | None = None,
        dedup_expires_at: float | None = None,
    ) -> None:
        """Record a trigger fire after task creation succeeds.

        Pass ``produced=False`` for a run that completed but found no work. The
        record is still appended -- ``get_fire_history`` shows it, so "it ran
        and found nothing" stays visible -- but it does not reset the cooldown
        clock (see :meth:`_last_fire_time`).

        Keyword-only and defaulted, so every existing caller keeps recording a
        productive fire without changing a line.
        """
        record = TriggerFireRecord(
            trigger_name=trigger_name,
            source=source,
            fired_at=time.time(),
            task_id=task_id,
            dedup_key=dedup_key,
            event_summary=summary,
            produced=produced,
            cooldown_scope=cooldown_scope,
        )
        self._record_fire(record, dedup_expires_at=dedup_expires_at)

    # -- Direct-route governance ---------------------------------------------

    def gate_direct_task(self, event: TriggerEvent) -> TriggerGateResult:
        """Decide whether ``triggers.yaml`` governance suppresses a task a
        production route is about to build directly from its own mapper.

        Routes such as the GitHub/GitLab webhook handlers normalize the
        inbound payload and build task content themselves rather than
        through :meth:`evaluate`'s template rendering. This checks only the
        *governance* half of the pipeline - filters, cooldown, dedup, and the
        other per-trigger conditions - for the first enabled trigger
        configured for ``event.source`` whose filters match; the mapper's own
        payload content is untouched either way, so triggers.yaml governs
        whether a task is created, not what it says.

        Returns a :class:`TriggerGateResult`. See its docstring for how to
        read ``trigger_name``/``suppressed``/``dedup_key``.
        """
        if self.is_disabled:
            return TriggerGateResult(None, False, None, None)

        self._try_reload_config()
        for trigger in self._configs:
            if not trigger.enabled or trigger.source != event.source:
                continue
            # Evaluate positive source scope filters WITHOUT _DEFAULT_EXCLUDE_SENDERS
            # ("bernstein[bot]", "github-actions[bot]") or _DEFAULT_EXCLUDE_COMMIT_PATTERNS.
            # On direct routes, a filter non-match is an ungoverned pass-through, so
            # applying evaluate()'s loop-prevention defaults here inverted them and let
            # bot-triggered pushes and workflow_run failures bypass cooldown and dedup.
            if not _matches_source_filter(event, trigger, include_default_exclusions=False):
                continue
            explicit_exclude_senders = _str_list_filter(trigger.filters, "exclude_senders")
            if event.sender and event.sender in explicit_exclude_senders:
                logger.info("Trigger %s suppressed a direct %s task: sender excluded", trigger.name, event.source)
                return TriggerGateResult(trigger.name, True, "sender excluded", None)

            # An enabled trigger for this source has matching filters -
            # governance now applies to this event.
            dedup_key = compute_dedup_key(trigger.name, event)
            dedup_expires_at = None
            if event.source in {"gitlab_webhook", "webhook", "slack", "github_workflow_run"}:
                # A reserved delivery is reconciled even when cooldown history is unavailable.
                with self._dedup_lock():
                    self._load_dedup_cache()
                    reserved = self._check_dedup(dedup_key)
                    if reserved:
                        dedup_expires_at = self._dedup_cache[dedup_key]
                reason = "deduplicated" if reserved else self._check_conditions(trigger, event)
            else:
                reason = self._check_conditions(trigger, event)
                if reason is None and self._check_dedup(dedup_key):
                    reason = "deduplicated"
            if reason is not None:
                logger.info("Trigger %s suppressed a direct %s task: %s", trigger.name, event.source, reason)
                return TriggerGateResult(trigger.name, True, reason, None, dedup_expires_at)

            cooldown_s = trigger.conditions.get("cooldown_s", 300)
            if type(cooldown_s) not in (int, float) or not math.isfinite(cooldown_s):
                raise ValueError("Invalid webhook cooldown")
            claimed, dedup_expires_at = self._claim_dedup_reservation(dedup_key, int(max(cooldown_s, 300)))
            if not claimed:
                logger.info("Trigger %s suppressed a direct %s task: deduplicated", trigger.name, event.source)
                return TriggerGateResult(trigger.name, True, "deduplicated", None, dedup_expires_at)
            self._record_rate()
            logger.info("Trigger %s governance passed for a direct %s task", trigger.name, event.source)
            return TriggerGateResult(trigger.name, False, None, dedup_key, dedup_expires_at)

        if self._config_unreadable:
            return TriggerGateResult("triggers.yaml", True, "trigger policy unavailable", None)
        for source, name in self._quarantined_sources.items():
            if source is None or source == event.source:
                return TriggerGateResult(name, True, "declaration quarantined", None)
        return TriggerGateResult(None, False, None, None)

    # -- Cron evaluation (called from orchestrator tick) ---------------------

    def evaluate_cron_triggers(self) -> list[TriggerEvent]:
        """Evaluate all cron triggers against the current time.

        Returns a list of synthesized TriggerEvents for cron triggers that
        should fire this minute. Safe to call on every orchestrator tick
        (3s) - uses cron_state to prevent double-firing within the same minute.
        """
        try:
            from croniter import croniter
        except ImportError:
            return []

        self._try_reload_config()
        events: list[TriggerEvent] = []
        now = time.time()
        current_minute = time.strftime("%Y-%m-%dT%H:%M", time.localtime(now))

        for trigger in self._configs:
            if not trigger.enabled or trigger.source != "cron" or not trigger.schedule:
                continue

            # Already fired this minute?
            if self._cron_state.get(trigger.name) == current_minute:
                continue

            try:
                # croniter accepts a Unix timestamp, a datetime, or None - not
                # a struct_time; ``now`` is already a float epoch.
                cron = croniter(trigger.schedule, now)
                prev_fire = cron.get_prev(float)
                # If the previous fire time is within this minute, fire
                prev_minute = time.strftime("%Y-%m-%dT%H:%M", time.localtime(prev_fire))
                # get_prev is strictly-before its anchor, so a tick landing
                # exactly on a fire instant reports the fire *before* it and the
                # schedule reads as not due. match() answers that one instant.
                # It is consulted only after get_prev has already said "not
                # due", so it can add a fire and never suppress one - and it
                # leaves a sub-minute schedule's phase alone, which anchoring
                # the search on the next minute would not.
                if prev_minute != current_minute and not croniter.match(
                    trigger.schedule, datetime.datetime.fromtimestamp(now)
                ):
                    continue
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                logger.error("Invalid cron expression for trigger %s: %s", trigger.name, exc)
                continue

            event = TriggerEvent(
                source="cron",
                timestamp=now,
                raw_payload={"trigger_name": trigger.name, "schedule": trigger.schedule},
                message=f"Cron trigger: {trigger.name}",
                metadata={"cron_name": trigger.name},
            )
            events.append(event)

            # Mark as fired for this minute. The in-memory entry is what
            # suppresses a re-fire on the next tick; the file only carries that
            # across a restart.
            self._cron_state[trigger.name] = current_minute
            self._cron_state_dirty = True

        self._flush_cron_state()
        return events

    def _flush_cron_state(self) -> None:
        """Persist pending cron state, tolerating a failed write.

        Runs once per pass rather than per fire, and unconditionally while
        state is pending, so a dropped write is retried on the next pass
        instead of waiting for some trigger to fire again. A write that never
        lands costs at most a duplicate fire after a restart within the same
        minute; letting the error escape would strand the whole tick, which is
        the failure this module already fixed once.
        """
        if not self._cron_state_dirty:
            return
        try:
            self._save_cron_state()
        except OSError as exc:
            logger.error("Could not persist cron state (will retry next pass): %s", exc)
            return
        self._cron_state_dirty = False

    # -- Summary for CLI ----------------------------------------------------

    def list_triggers(self) -> list[dict[str, Any]]:
        """Return a summary of all configured triggers for CLI display."""
        self._try_reload_config()
        result: list[dict[str, Any]] = []
        for trigger in self._configs:
            last_fire = self._last_fire_time(trigger.name)
            result.append(
                {
                    "name": trigger.name,
                    "source": trigger.source,
                    "enabled": trigger.enabled,
                    "schedule": trigger.schedule,
                    "last_fired": last_fire,
                    "filters": trigger.filters,
                }
            )
        return result
