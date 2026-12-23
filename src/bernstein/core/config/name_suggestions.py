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
import stat
from contextlib import suppress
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
    except ValueError:  # no file can have this name, for example one with a null character
        return False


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


def _templates_dir(directory: Path) -> Path:
    """Return the templates a run in *directory* reads.

    Ones that must not be entered raise ``OSError``: on Python 3.14
    ``get_templates_dir`` would take them for missing and go on to the next place.
    """
    for place in (directory / ".bernstein" / "templates", directory / "templates"):
        with suppress(FileNotFoundError, NotADirectoryError):
            if stat.S_ISDIR(place.stat().st_mode):
                return place
    return get_templates_dir(directory)


def _known_roles(team: Iterable[str], seed_dir: Path, workdir: Path) -> set[str]:
    """Return the built-in roles, those of the Agency catalog and those with a prompt in the templates.

    A run starts a role from the skill of that name, else from its prompt in
    ``roles/``. It reads the templates of its working directory, which is not
    the seed's directory for a seed such as ``configs/bernstein.yaml``; both
    count.

    A *team* entry also counts when the file system finds its prompt under
    another spelling, as macOS does for letter case and Unicode normalization.
    A policy entry gets no such allowance: it applies to the exact name only.
    """
    from bernstein.agents.agency_provider import AgencyProvider

    known = {*KNOWN_ROLES, *AgencyProvider(AgencyProvider.default_cache_path()).division_roles()}
    for templates in {_templates_dir(seed_dir), _templates_dir(workdir)}:
        known |= _directories_with("SKILL.md", templates / "skills")
        known |= _directories_with("system_prompt.md", templates / "roles")
        known.update(name for name in team if _may_be_file(templates / "roles" / name / "system_prompt.md"))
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


def _misspelt_roles(config: SeedConfig, seed_dir: Path, workdir: Path | None) -> list[_Finding]:
    team = config.team if isinstance(config.team, list) else []
    # "default" is the policy entry for roles that have none of their own.
    policy = [role for role in config.role_model_policy or {} if role != "default"]
    if not team and not policy:
        return []
    known = _known_roles(team, seed_dir, workdir or Path.cwd())
    found = [
        (field, name, meant)
        for field, names in (("team", team), ("role_model_policy", policy))
        for name in dict.fromkeys(names)
        if (meant := closest_name(name, known)) is not None
    ]
    # Looking through the installed packages takes a moment, so it is left until a name looks misspelt.
    return [] if found and _has_unlisted_roles(config) else found


def _misspelt_adapters(config: SeedConfig, adapters: Collection[str]) -> list[_Finding]:
    from bernstein.adapters.registry import provider_aliases, provider_name_resolves, removed_adapter_message

    # A spawn looks a name up in lower case, so it would refuse a custom adapter registered with capitals.
    accepted = {*adapters, *provider_aliases()}
    known = sorted(name for name in accepted if name == "auto" or provider_name_resolves(name))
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


def warn_misspelt_names(
    config: SeedConfig, *, adapters: Collection[str], seed_dir: Path, workdir: Path | None = None
) -> None:
    """Warn about likely misspellings in ``team`` and ``role_model_policy``.

    Args:
        config: The validated seed.
        adapters: Every name accepted as an adapter selection.
        seed_dir: Directory of the seed file.
        workdir: Directory the run works in; the current one if not given.
    """
    for check in (
        lambda: _misspelt_roles(config, seed_dir, workdir),
        lambda: _misspelt_adapters(config, adapters),
    ):
        try:
            found = check()
        except Exception as exc:
            # Unreadable templates, broken metadata of an installed package or an
            # adapter with malformed aliases. Whatever needs those reports them. The
            # text of the error can name a directory of the user, so only its type is logged.
            logger.debug("Names in the seed file not checked: %s", type(exc).__name__)
            continue
        for field, name, suggestion in found:
            logger.warning(
                "Unknown name '%s' in %s of the seed file; did you mean '%s'?", _shown(name), field, _shown(suggestion)
            )
