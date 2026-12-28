"""Move ticket files between the backlog directories without losing one.

People write tickets by hand and can save one again while Bernstein has taken
it, so two files with the same name can hold different text.
"""

from __future__ import annotations

import filecmp
import itertools
import logging
import os
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

# ``123-title.yaml`` and ``123.yaml``, but not ``2026-05-07-title.md``.
_NUMBERED_RE = re.compile(r"(?!\d{4}-\d{2}-\d{2})(\d+)[-.]")


def ticket_key(ticket: Path) -> str:
    """Return what identifies *ticket*: its number, or its whole name when it has none."""
    match = _NUMBERED_RE.match(ticket.name)
    return match.group(1) if match else ticket.stem


def move_ticket(ticket: Path, directory: Path, *, rename: bool = False) -> bool:
    """Move *ticket* into *directory*. Never overwrites, and never raises.

    Args:
        ticket: File to move. An exact copy of it in *directory* makes it
            redundant, and it is deleted.
        directory: Existing directory that receives it.
        rename: Add a number to the name when another ticket has it. Otherwise
            *ticket* stays where it is, and the log says so.

    Returns:
        True when *ticket* is now in *directory*.
    """
    try:
        for attempt in itertools.count(1):
            target = directory / (ticket.name if attempt == 1 else f"{ticket.stem}-{attempt}{ticket.suffix}")
            if not os.path.lexists(target):
                ticket.rename(target)
                return True
            if target.exists() and target.samefile(ticket):
                return True  # One of the directories is a link to the other.
            if target.is_file() and filecmp.cmp(ticket, target, shallow=False):
                ticket.unlink()
                return True
            if not rename:
                logger.warning("Leaving ticket %s in place: %s has another version of it", ticket, target)
                return False
    except FileNotFoundError:
        pass  # Another cleanup path has moved it.
    except OSError as exc:
        logger.warning("Failed to move ticket %s: %s", ticket, exc)
    return False
