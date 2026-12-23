"""Child-local transport and validation of an explicitly selected seed."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bernstein.core.config.seed_config import SeedOverrides
from bernstein.core.config.seed_parser import parse_launch_seed

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.config.seed_config import SeedConfig


def apply_selected_seed(
    env: dict[str, str], seed_path: Path | None, overrides: SeedOverrides | None = None, *, workdir: Path
) -> SeedConfig | None:
    """Revalidate the selected file before every launch, including recovery."""
    if seed_path is None:
        return None
    selected = seed_path.resolve()
    # The watchdog inherits the scoped launch inputs. A supervisor thread
    # holds its own copy so independent launches never share overrides.
    overrides = overrides or SeedOverrides.for_child(selected, env) or SeedOverrides()
    seed = parse_launch_seed(selected, from_plan=overrides.from_plan, apply_tuning=False, workdir=workdir)
    env["BERNSTEIN_SEED_PATH"] = str(selected)
    overrides.bind(env, selected)
    return overrides.apply(seed)
