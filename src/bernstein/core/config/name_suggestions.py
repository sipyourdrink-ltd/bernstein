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

from bernstein import get_templates_dir
from bernstein.core.log_safe import for_log
from bernstein.core.planning.plan_schema import KNOWN_ROLES

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from bernstein.core.config.seed_config import SeedConfig

    #: Where a name stands in the seed file, the name, and the one it resembles.
    _Finding = tuple[str, str, str]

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


def _may_exist(path: Path) -> bool:
    """Return ``False`` when *path* is missing, but not when it cannot be read."""
    try:
        path.stat()
    except OSError as exc:
        return not isinstance(exc, (FileNotFoundError, NotADirectoryError))
    return True


def _subdirectories(directory: Path, holding: str = "") -> set[str]:
    """Return the names of the directories in *directory* with the file *holding*.

    None if *directory* is missing. One that cannot be read raises ``OSError``;
    ``Path.is_dir`` would report it as missing on Python 3.14.
    """
    try:
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries if entry.is_dir()]
    except (FileNotFoundError, NotADirectoryError):
        return set()
    return {name for name in names if _may_exist(directory / name / holding)}


def _known_roles(team: Iterable[str], seed_dir: Path) -> set[str]:
    """Return the built-in roles and those with a prompt in the templates.

    A run starts a role from the skill of that name, else from its prompt in
    ``roles/``. It reads the templates of its working directory, which is not
    the seed's directory for a seed such as ``configs/bernstein.yaml``; both
    count.

    A *team* entry also counts when the file system finds its prompt under
    another spelling, as macOS does for letter case and Unicode normalization.
    A policy entry gets no such allowance: it applies to the exact name only.
    """
    known = set(KNOWN_ROLES)
    for templates in {get_templates_dir(seed_dir), get_templates_dir(Path.cwd())}:
        known |= _subdirectories(templates / "skills", "SKILL.md")
        known |= _subdirectories(templates / "roles", "system_prompt.md")
        known.update(name for name in team if os.path.isfile(templates / "roles" / name / "system_prompt.md"))
    return known


def _has_unlisted_roles(config: SeedConfig) -> bool:
    """Return whether a run may know roles that only loading them would tell.

    An agent catalog with roles of its own and an installed skill plugin add
    such roles.
    """
    from bernstein.core.skills.sources.plugin import PLUGIN_ENTRY_POINT_GROUP

    catalogs = config.catalogs.entries if config.catalogs is not None else []
    return bool(
        config.agent_catalog
        or any(entry.type == "generic" for entry in catalogs)
        or entry_points(group=PLUGIN_ENTRY_POINT_GROUP)
    )


def _agency_roles() -> set[str]:
    """Return the roles the downloaded Agency catalog can add: one per division."""
    from bernstein.agents.agency_provider import (
        AgencyProvider,
        _division_to_role,  # type: ignore[reportPrivateUsage]
    )

    return {_division_to_role(division) for division in _subdirectories(AgencyProvider.default_cache_path())}


def _misspelt_roles(config: SeedConfig, seed_dir: Path) -> list[_Finding]:
    team = config.team if isinstance(config.team, list) else []
    # "default" is the policy entry for roles that have none of their own.
    policy = [role for role in config.role_model_policy or {} if role != "default"]
    if not team and not policy:
        return []
    known = _known_roles(team, seed_dir)
    found = [
        (field, name, suggestion)
        for field, names in (("team", team), ("role_model_policy", policy))
        for name in dict.fromkeys(names)
        if (suggestion := closest_name(name, known)) is not None
    ]
    if not found or _has_unlisted_roles(config):
        return []
    agency = _agency_roles()
    return [finding for finding in found if finding[1] not in agency]


def _misspelt_adapters(config: SeedConfig, adapters: Collection[str]) -> list[_Finding]:
    from bernstein.adapters.registry import provider_name_resolves, removed_adapter_message

    found: list[_Finding] = []
    for role, settings in (config.role_model_policy or {}).items():
        cli = settings.get("cli")
        if not isinstance(cli, str) or cli.strip() == "auto":
            continue
        name = cli.strip()
        matches = difflib.get_close_matches(name.lower(), sorted(adapters), n=1, cutoff=_CUTOFF)
        # Only a value that a spawn would refuse without telling the reason.
        if matches and removed_adapter_message(name) is None and not provider_name_resolves(name):
            found.append((f"role_model_policy.{_shown(role)}.cli", cli, matches[0]))
    return found


def warn_misspelt_names(config: SeedConfig, *, adapters: Collection[str], seed_dir: Path) -> None:
    """Warn about likely misspellings in ``team`` and ``role_model_policy``.

    Args:
        config: The validated seed.
        adapters: Every name accepted as an adapter selection.
        seed_dir: Directory of the seed file.
    """
    for check in (lambda: _misspelt_roles(config, seed_dir), lambda: _misspelt_adapters(config, adapters)):
        try:
            found = check()
        except Exception as exc:
            # Unreadable templates, broken metadata of an installed package or an
            # adapter with malformed aliases. Whatever needs those reports them.
            logger.debug("Names in the seed file not checked: %s", _shown(exc))
            continue
        for field, name, suggestion in found:
            logger.warning(
                "Unknown name '%s' in %s of the seed file; did you mean '%s'?", _shown(name), field, _shown(suggestion)
            )
