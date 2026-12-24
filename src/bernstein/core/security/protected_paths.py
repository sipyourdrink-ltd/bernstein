"""Files that agent work may change only with a person's approval.

They decide how later work is checked (the project rules, the run
configuration, the CI workflows) or belong to the run itself. A change to one
of them is held in every approval mode.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bernstein.core.config.run_overlay import RUN_CONFIG_PATHS

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["protected_paths"]

#: Top-level directories whose whole content is protected.
_PROTECTED_DIRS: frozenset[str] = frozenset({".sdd", ".git", ".github", ".bernstein"})

#: Single protected files, relative to the repository root.
_PROTECTED_FILES: frozenset[str] = RUN_CONFIG_PATHS | {".bashrc", ".bash_profile", ".zshrc", ".profile"}


def protected_paths(paths: Iterable[str]) -> list[str]:
    """Return the protected ones among *paths*, in the order given.

    Case is ignored: on the default macOS and Windows file systems
    ``.GitHub/x`` and ``.github/x`` are the same file. The name of a protected
    directory counts as well, because a commit can put a symbolic link there.

    Args:
        paths: Paths relative to the repository root.

    Returns:
        The paths that need a person's approval.
    """
    return [path for path in paths if _is_protected(path)]


def _is_protected(path: str) -> bool:
    name = path.removeprefix("./").lstrip("/").casefold()
    return name in _PROTECTED_FILES or name.split("/", 1)[0] in _PROTECTED_DIRS
