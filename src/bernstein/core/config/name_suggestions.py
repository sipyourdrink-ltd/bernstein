"""Warn about role and adapter names in a seed file that look misspelt.

A warning only. Custom role names are legitimate, so nothing is rejected or
rewritten, and a name that resembles no known one is left alone.
"""

from __future__ import annotations

import difflib
import logging
from typing import TYPE_CHECKING

from bernstein import _BUNDLED_TEMPLATES_DIR, get_templates_dir  # type: ignore[reportPrivateUsage]
from bernstein.core.planning.plan_schema import KNOWN_ROLES

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping
    from pathlib import Path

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


def _known_roles(workdir: Path) -> set[str]:
    """Built-in roles plus the role templates bundled and visible from *workdir*."""
    known = set(KNOWN_ROLES)
    for templates in (_BUNDLED_TEMPLATES_DIR, get_templates_dir(workdir)):
        roles = templates / "roles"
        if roles.is_dir():
            known.update(path.name for path in roles.iterdir() if path.is_dir() and not path.name.startswith("_"))
    return known


def _warn(field: str, names: Iterable[str], known: Collection[str]) -> None:
    for name in names:
        suggestion = closest_name(name, known)
        if suggestion is not None:
            logger.warning("Unknown name %r in %s of the seed file; did you mean %r?", name, field, suggestion)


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
        workdir: Directory of the seed file, searched for role templates.
    """
    policy = role_model_policy or {}
    roles = _known_roles(workdir)
    if isinstance(team, list):
        _warn("team", team, roles)
    # "default" is the policy entry for roles that have none of their own.
    _warn("role_model_policy", (role for role in policy if role != "default"), roles)
    for role, settings in policy.items():
        cli = settings.get("cli")
        if isinstance(cli, str):
            _warn(f"role_model_policy.{role}.cli", [cli], adapters)
