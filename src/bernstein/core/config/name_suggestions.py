"""Warn about role and adapter names in a seed file that look misspelt.

A warning only. Custom role names are legitimate, so nothing is rejected or
rewritten, and a name that resembles no known one is left alone. The warning
prints seed values, so call it only once the whole seed has validated. What it
cannot check it skips: loading a seed must not fail or change because of it,
and neither may a later lookup in the adapter registry.
"""

from __future__ import annotations

import difflib
import logging
import os
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING

from bernstein import _BUNDLED_TEMPLATES_DIR  # type: ignore[reportPrivateUsage]
from bernstein.core.log_safe import for_log
from bernstein.core.planning.plan_schema import KNOWN_ROLES

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from bernstein.core.config.seed_config import SeedConfig

logger = logging.getLogger(__name__)

#: Stricter than the difflib default of 0.6, which would read a custom
#: ``data-engineer`` as ``ml-engineer`` (0.75) or ``devsecops`` as ``devops`` (0.8).
_CUTOFF = 0.84


def closest_name(value: str, known: Collection[str]) -> str | None:
    """Return the known name *value* appears to misspell, else ``None``."""
    if value in known:
        return None
    matches = difflib.get_close_matches(value, sorted(known), n=1, cutoff=_CUTOFF)
    return matches[0] if matches else None


def _shown(value: object) -> str:
    """Return *value* for a log line: one line, visible characters, bounded."""
    return for_log(value, limit=80, escape_nonprintable=True)


def _warn(field: str, name: str, suggestion: str) -> None:
    logger.warning(
        "Unknown name '%s' in %s of the seed file; did you mean '%s'?", _shown(name), field, _shown(suggestion)
    )


def _subdirectories(directory: Path) -> set[str]:
    """Return the names of the directories in *directory*, none if it is missing.

    One that cannot be read raises ``OSError``; ``Path.is_dir`` would report it
    as missing on Python 3.14.
    """
    try:
        with os.scandir(directory) as entries:
            return {entry.name for entry in entries if entry.is_dir()}
    except (FileNotFoundError, NotADirectoryError):
        return set()


def _known_roles(team: Iterable[str], seed_dir: Path) -> set[str]:
    """Return the built-in roles and those the template directories provide.

    A run offers every directory in ``roles/`` as a role and starts one from a
    skill of the same name too. It reads the templates of its working directory,
    which is not the seed's directory for a seed such as
    ``configs/bernstein.yaml``; both count.

    A *team* entry also counts when the file system finds its directory under
    another spelling, as macOS does for letter case and Unicode normalization.
    A policy entry gets no such allowance: it applies to the exact name only.
    """
    known = set(KNOWN_ROLES)
    projects = (root / name for root in (seed_dir, Path.cwd()) for name in (".bernstein/templates", "templates"))
    for templates in (_BUNDLED_TEMPLATES_DIR, *projects):
        known |= _subdirectories(templates / "roles") | _subdirectories(templates / "skills")
        known.update(name for name in team if os.path.isdir(templates / "roles" / name))
    return known


def _has_unlisted_roles(config: SeedConfig) -> bool:
    """Return whether a run may know roles that no template directory shows.

    An agent catalog with roles of its own and an installed skill plugin add
    them, and only loading those tells which.
    """
    from bernstein.core.skills.sources.plugin import PLUGIN_ENTRY_POINT_GROUP

    catalogs = config.catalogs.entries if config.catalogs is not None else []
    return bool(
        config.agent_catalog
        or any(entry.type == "generic" for entry in catalogs)
        or entry_points(group=PLUGIN_ENTRY_POINT_GROUP)
    )


def _warn_roles(config: SeedConfig, seed_dir: Path) -> None:
    team = config.team if isinstance(config.team, list) else []
    # "default" is the policy entry for roles that have none of their own.
    policy = [role for role in config.role_model_policy or {} if role != "default"]
    if not team and not policy:
        return
    try:
        known = _known_roles(team, seed_dir)
    except OSError as exc:
        logger.debug("Role names not checked, templates are unreadable: %s", _shown(exc))
        return
    found = [
        (field, name, suggestion)
        for field, names in (("team", team), ("role_model_policy", policy))
        for name in names
        if (suggestion := closest_name(name, known)) is not None
    ]
    if found and not _has_unlisted_roles(config):
        for field, name, suggestion in found:
            _warn(field, name, suggestion)


def _adapter_suggestion(value: str, adapters: Collection[str]) -> str | None:
    """Return the adapter a ``cli`` value misspells, if a spawn would refuse it."""
    from bernstein.adapters.registry import provider_name_resolves, removed_adapter_message

    name = value.strip()
    matches = difflib.get_close_matches(name.lower(), sorted(adapters), n=1, cutoff=_CUTOFF)
    if not matches or name == "auto" or removed_adapter_message(name) is not None:
        return None
    try:
        return None if provider_name_resolves(name) else matches[0]
    except Exception as exc:
        # A third-party adapter with malformed aliases. The spawn reports that.
        logger.debug("Adapter name not checked, the registry cannot be read: %s", _shown(exc))
        return None


def warn_misspelt_names(config: SeedConfig, *, adapters: Collection[str], seed_dir: Path) -> None:
    """Warn about likely misspellings in ``team`` and ``role_model_policy``.

    Args:
        config: The validated seed.
        adapters: Every name accepted as an adapter selection.
        seed_dir: Directory of the seed file.
    """
    _warn_roles(config, seed_dir)
    for role, settings in (config.role_model_policy or {}).items():
        cli = settings.get("cli")
        if isinstance(cli, str):
            suggestion = _adapter_suggestion(cli, adapters)
            if suggestion is not None:
                _warn(f"role_model_policy.{_shown(role)}.cli", cli, suggestion)
