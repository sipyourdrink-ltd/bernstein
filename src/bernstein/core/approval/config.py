"""Settings of the interactive approval queue.

Kept apart from the gate and the queue so that an adapter can read how long a
call may wait without importing either.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml

logger = logging.getLogger(__name__)

#: Default time-to-live for a queued approval, in seconds.
DEFAULT_TTL_SECONDS: int = 600

#: Longest time-to-live that ``bernstein.yaml`` can set: seven days, in seconds.
MAX_TTL_SECONDS: int = 7 * 24 * 60 * 60

#: How long recording the rejection that ends a wait may take, in seconds. The
#: waiter is denied when it is not recorded by then.
SETTLE_LIMIT_SECONDS: int = 15


@dataclass(frozen=True)
class ApprovalConfig:
    """``approvals:`` section of ``bernstein.yaml``.

    Attributes:
        interactive: When ``True`` the gate queues missed calls for
            operator review. When ``False`` the gate is a no-op and the
            caller falls back to whatever legacy ask-mode behaviour was
            configured.
        timeout_seconds: How long the gate blocks waiting for a
            decision. Defaults to ten minutes. A value read from
            ``bernstein.yaml`` is held between one second and
            ``MAX_TTL_SECONDS``.
        smart_auto_approve: When ``True`` a classifier APPROVE verdict
            short-circuits the queue and auto-approves the call. The
            default is ``False`` (fail-closed): a classifier APPROVE only
            suppresses an interactive prompt when the operator has opted
            in. The classifier deny-list and write-tool ASK rules apply
            regardless of this flag - this flag only controls whether a
            *safe* verdict skips human review, never whether a *risky*
            one is blocked.
    """

    interactive: bool = False
    timeout_seconds: int = DEFAULT_TTL_SECONDS
    smart_auto_approve: bool = False


def load_approval_config(workdir: Path | None = None) -> ApprovalConfig:
    """Read the ``approvals:`` block from ``bernstein.yaml``.

    Missing fields fall back to safe defaults (``interactive=False`` so
    existing headless runs are unaffected).
    """
    root = workdir if workdir is not None else Path.cwd()
    path = root / "bernstein.yaml"
    if not path.exists():
        return ApprovalConfig()
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Could not read bernstein.yaml for approval config: %s", exc)
        return ApprovalConfig()
    if not isinstance(raw, dict):
        return ApprovalConfig()
    raw_section: object = cast("dict[str, Any]", raw).get("approvals")
    if not isinstance(raw_section, dict):
        return ApprovalConfig()
    section = cast("dict[str, Any]", raw_section)
    interactive = bool(section.get("interactive", False))
    timeout = int(section.get("timeout_seconds", DEFAULT_TTL_SECONDS))
    smart_auto_approve = bool(section.get("smart_auto_approve", False))
    return ApprovalConfig(
        interactive=interactive,
        timeout_seconds=min(max(1, timeout), MAX_TTL_SECONDS),
        smart_auto_approve=smart_auto_approve,
    )
