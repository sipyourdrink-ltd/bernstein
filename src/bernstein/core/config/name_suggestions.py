"""Warn about role and adapter names in a seed file that look misspelt.

A warning only. Custom role names are legitimate, so nothing is rejected or
rewritten, and a name that resembles no known one is left alone. The warning
prints seed values, so call it only once the whole seed has validated. What it
cannot check it skips: loading a seed must not fail or change because of it.
"""

from __future__ import annotations

import difflib
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from bernstein import _BUNDLED_TEMPLATES_DIR  # type: ignore[reportPrivateUsage]
from bernstein.core.log_safe import for_log
from bernstein.core.planning.plan_schema import KNOWN_ROLES

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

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


def _template_roles(directory: Path) -> set[str]:
    """Return the roles in *directory* that have a system prompt.

    A missing directory has none. One that cannot be read raises ``OSError``;
    ``Path.is_dir`` would report it as missing on Python 3.14.
    """
    roles: set[str] = set()
    try:
        names = os.listdir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return roles
    for name in names:
        try:
            (directory / name / "system_prompt.md").stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        roles.add(name)
    return roles


def _known_roles(seed_dir: Path) -> set[str] | None:
    """Return the built-in and template roles, or ``None`` when unreadable.

    A run reads role templates from its working directory, which is not the
    seed's directory for a seed such as ``configs/bernstein.yaml``; both count.
    """
    known = set(KNOWN_ROLES)
    try:
        known |= _template_roles(_BUNDLED_TEMPLATES_DIR / "roles")
        for root in (seed_dir, Path.cwd()):
            for templates in (root / ".bernstein" / "templates", root / "templates"):
                known |= _template_roles(templates / "roles")
    except OSError as exc:
        logger.debug("Role names not checked, templates are unreadable: %s", _shown(exc))
        return None
    return known


def _warn(field: str, name: str, suggestion: str) -> None:
    logger.warning(
        "Unknown name '%s' in %s of the seed file; did you mean '%s'?", _shown(name), field, _shown(suggestion)
    )


def _warn_roles(field: str, names: Iterable[str], known: Collection[str]) -> None:
    for name in names:
        suggestion = closest_name(name, known)
        if suggestion is not None:
            _warn(field, name, suggestion)


def _adapter_suggestion(value: str, adapters: Collection[str]) -> str | None:
    """Return the adapter a ``cli`` value misspells, if a spawn would refuse it."""
    from bernstein.adapters.registry import adapter_name_for_provider, removed_adapter_message

    name = value.strip()
    matches = difflib.get_close_matches(name.lower(), sorted(adapters), n=1, cutoff=_CUTOFF)
    if not matches or name == "auto":
        return None
    try:
        # The same resolution the spawner applies, so every alias it accepts is silent.
        accepted = adapter_name_for_provider(name, "") is not None or removed_adapter_message(name) is not None
    except Exception as exc:
        # Two registered adapters that claim one alias. The spawn reports that.
        logger.debug("Adapter names not checked, the registry cannot resolve them: %s", _shown(exc))
        return None
    return None if accepted else matches[0]


def warn_misspelt_names(
    *,
    team: str | list[str],
    role_model_policy: Mapping[str, Mapping[str, object]] | None,
    adapters: Collection[str],
    workdir: Path,
) -> None:
    """Warn about likely misspellings in ``team`` and ``role_model_policy``.

    Args:
        team: Parsed ``team`` value, ``"auto"`` or a list of role names.
        role_model_policy: Parsed ``role_model_policy``, or ``None``.
        adapters: Every name accepted as an adapter selection.
        workdir: Directory of the seed file.
    """
    policy = role_model_policy or {}
    if not policy and not isinstance(team, list):
        return
    roles = _known_roles(workdir)
    if roles is not None:
        if isinstance(team, list):
            _warn_roles("team", team, roles)
        # "default" is the policy entry for roles that have none of their own.
        _warn_roles("role_model_policy", (role for role in policy if role != "default"), roles)
    for role, settings in policy.items():
        cli = settings.get("cli")
        if isinstance(cli, str):
            suggestion = _adapter_suggestion(cli, adapters)
            if suggestion is not None:
                _warn(f"role_model_policy.{_shown(role)}.cli", cli, suggestion)
