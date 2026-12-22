"""Warn about role and adapter names in a seed file that look misspelt.

A warning only. Custom role names are legitimate, so nothing is rejected or
rewritten, and a name that resembles no known one is left alone. The warning
prints seed values, so call it only once the whole seed has validated.
"""

from __future__ import annotations

import difflib
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from bernstein import _BUNDLED_TEMPLATES_DIR, get_templates_dir  # type: ignore[reportPrivateUsage]
from bernstein.core.knowledge.file_discovery import available_roles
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


def _known_roles(seed_dir: Path) -> set[str] | None:
    """Return the built-in and template roles, or ``None`` when unreadable.

    A run reads role templates from its working directory, which is not the
    seed's directory for a seed such as ``configs/bernstein.yaml``; both count.
    """
    known = set(KNOWN_ROLES)
    try:
        known.update(available_roles(_BUNDLED_TEMPLATES_DIR / "roles"))
        for root in (seed_dir, Path.cwd()):
            known.update(available_roles(get_templates_dir(root) / "roles"))
    except OSError as exc:
        logger.debug("Role names not checked, templates are unreadable: %s", exc)
        return None
    return known


def _warn(field: str, name: str, suggestion: str) -> None:
    logger.warning("Unknown name %r in %s of the seed file; did you mean %r?", name, field, suggestion)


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
    # The same resolution the spawner applies, so every alias it accepts is silent.
    if adapter_name_for_provider(name, "") is not None or removed_adapter_message(name) is not None:
        return None
    return matches[0]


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
                _warn(f"role_model_policy.{role}.cli", cli, suggestion)
