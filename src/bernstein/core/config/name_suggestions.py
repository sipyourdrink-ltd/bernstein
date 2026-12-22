"""Warn about role and adapter names in a seed file that look misspelt.

A warning only. Custom role names are legitimate, so nothing is rejected or
rewritten, and a name that resembles no known one is left alone. The warning
prints seed values, so call it only once the whole seed has validated. What it
cannot check it skips: loading a seed must not fail or change because of it,
and neither may a later lookup in the adapter registry.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import os
import stat
from concurrent.futures import ThreadPoolExecutor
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


def _may_be_file(path: Path) -> bool:
    """Return whether *path* is a file, and ``True`` when that cannot be read."""
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except OSError as exc:
        return not isinstance(exc, (FileNotFoundError, NotADirectoryError))


def _directories_with(file: str, directory: Path) -> set[str]:
    """Return the names of the directories in *directory* that hold *file*.

    None if *directory* is missing. One that cannot be read raises ``OSError``;
    ``Path.is_dir`` would report it as missing on Python 3.14.
    """
    try:
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries if entry.is_dir()]
    except (FileNotFoundError, NotADirectoryError):
        return set()
    return {name for name in names if _may_be_file(directory / name / file)}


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
        known |= _directories_with("SKILL.md", templates / "skills")
        known |= _directories_with("system_prompt.md", templates / "roles")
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
    """Return the roles of the downloaded Agency catalog, read the way a run reads it."""
    from bernstein.agents.agency_provider import AgencyProvider

    agents = AgencyProvider(AgencyProvider.default_cache_path()).fetch_agents()
    # In a thread of its own: the server loads seeds while its event loop runs.
    with ThreadPoolExecutor(1) as pool:
        return {agent.role for agent in pool.submit(asyncio.run, agents).result()}


def _misspelt_roles(config: SeedConfig, seed_dir: Path) -> list[_Finding]:
    team = config.team if isinstance(config.team, list) else []
    # "default" is the policy entry for roles that have none of their own.
    policy = [role for role in config.role_model_policy or {} if role != "default"]
    if not team and not policy:
        return []
    known = _known_roles(team, seed_dir)
    suspects = [
        (field, name)
        for field, names in (("team", team), ("role_model_policy", policy))
        for name in dict.fromkeys(names)
        if closest_name(name, known) is not None
    ]
    if not suspects or _has_unlisted_roles(config):
        return []
    # Reading the catalog takes a moment, so it is left until a name looks misspelt.
    known |= _agency_roles()
    return [(field, name, meant) for field, name in suspects if (meant := closest_name(name, known)) is not None]


def _misspelt_adapters(config: SeedConfig, adapters: Collection[str]) -> list[_Finding]:
    from bernstein.adapters.registry import provider_aliases, provider_name_resolves, removed_adapter_message

    known = sorted({*adapters, *provider_aliases()})
    found: list[_Finding] = []
    for role, settings in (config.role_model_policy or {}).items():
        cli = settings.get("cli")
        if not isinstance(cli, str) or cli.strip() == "auto":
            continue
        name = cli.strip()
        matches = difflib.get_close_matches(name.lower(), known, n=1, cutoff=_CUTOFF)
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
