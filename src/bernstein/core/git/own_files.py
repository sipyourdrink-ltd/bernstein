"""Remember which files Bernstein itself put into an agent worktree.

Our exclude list hides some names from git in every worktree we create, such as
``.env`` or ``.claude/settings.local.json``. A file there can be ours or the only
copy of someone's work, and its name does not tell. So we note the hash of what
we write, in the git directory of the worktree, where it is never committed and
goes away together with the worktree.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

_RECORD_NAME = "bernstein-own-files.json"


def write_own_file(checkout: Path, path: Path, content: str) -> None:
    """Write *content* to *path* in *checkout* and remember that it is ours.

    When someone else's file is there, *content* may include parts of it, so the
    result does not count as ours. Raises ``OSError`` when the file cannot be
    written; a missing note only means that cleanup keeps a copy of the file.
    """
    ours = not os.path.lexists(path) or is_own_file(checkout, path)
    path.write_text(content, encoding="utf-8")
    if ours:
        record_own_file(checkout, path)


def record_own_file(checkout: Path, path: Path) -> None:
    """Remember that we wrote what *path* holds now. Never raises."""
    try:
        record = _record_path(checkout)
        if record is None:
            return
        known = _read_record(record)
        known[_name(checkout, path)] = _digest(path)
        record.write_text(json.dumps(known, indent=2), encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.debug("Could not note %s as our own file: %s", path, exc)


def is_own_file(checkout: Path, path: Path) -> bool:
    """Return True when *path* holds exactly what we wrote there; False when nobody can tell."""
    try:
        record = _record_path(checkout)
        if record is None or path.is_symlink():
            return False
        noted = _read_record(record).get(_name(checkout, path))
        return noted is not None and noted == _digest(path)
    except (OSError, ValueError):
        return False


def _record_path(checkout: Path) -> Path | None:
    """Return where the notes of the linked worktree *checkout* are, or ``None`` for anything else.

    Reads the ``.git`` file instead of asking git, because this runs while an
    agent is being started.
    """
    link = checkout / ".git"
    if not link.is_file():  # A directory in the main checkout.
        return None
    prefix, _, target = link.read_text(encoding="utf-8").rstrip("\n").partition(": ")
    git_dir = checkout / target
    # A submodule has a ``.git`` file too, but only a linked worktree shares the directory of another checkout.
    if prefix != "gitdir" or not (git_dir / "commondir").is_file():
        return None
    return git_dir / _RECORD_NAME


def _read_record(record: Path) -> dict[str, str]:
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return {str(name): str(digest) for name, digest in data.items()} if isinstance(data, dict) else {}


def _name(checkout: Path, path: Path) -> str:
    return path.relative_to(checkout).as_posix()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
