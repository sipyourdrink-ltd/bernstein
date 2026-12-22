"""A run with a mistake in ``.bernstein/rules.yaml`` is refused before any agent starts.

The merge step blocks on such a file, so without this check every agent would do
its work, bill for it, and then have it held for the same reason.
"""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from bernstein.core.orchestration.bootstrap import bootstrap_from_goal, bootstrap_from_seed
from bernstein.core.orchestration.preflight import check_rules_file

_BROKEN = """\
rules:
  - id: no-print
    type: forbid_pattern
    pattern: 'print'
  - id: no-close-tag
    type: forbidden_pattern
    pattern: '[/bold]('
"""


def _write_rules(workdir: Path, text: str) -> None:
    (workdir / ".bernstein").mkdir()
    (workdir / ".bernstein" / "rules.yaml").write_text(text, encoding="utf-8")


def test_every_mistake_is_printed_as_written(tmp_path: Path) -> None:
    """A regex may look like console markup; the operator has to see it unchanged."""
    _write_rules(tmp_path, _BROKEN)
    out = io.StringIO()

    with (
        patch("bernstein.cli.utils.errors.console", Console(file=out, width=200)),
        pytest.raises(SystemExit) as exc,
    ):
        check_rules_file(tmp_path)

    assert exc.value.code == 3  # ExitCode.CONFIG
    printed = out.getvalue()
    assert "rule 'no-print': unknown type 'forbid_pattern'" in printed
    assert "rule 'no-close-tag': 'pattern' is not a valid regex" in printed
    assert "[/bold](" in printed


@pytest.mark.parametrize("text", [None, "rules: []\n", "enabled: false\n" + _BROKEN])
def test_nothing_to_refuse(text: str | None, tmp_path: Path) -> None:
    if text is not None:
        _write_rules(tmp_path, text)

    check_rules_file(tmp_path)  # must not raise


@pytest.mark.parametrize("from_seed", [True, False], ids=["seed", "goal"])
def test_no_server_and_no_agent_is_started(from_seed: bool, tmp_path: Path) -> None:
    _write_rules(tmp_path, _BROKEN)
    (tmp_path / ".sdd").mkdir()  # not a first run, so nothing is auto-configured

    with (
        patch("bernstein.core.orchestration.bootstrap.preflight_checks") as preflight,
        patch("bernstein.core.orchestration.bootstrap.supervised_server") as server,
        patch("bernstein.core.orchestration.bootstrap._start_spawner") as spawner,
        patch("bernstein.core.orchestration.bootstrap._start_watchdog") as watchdog,
        patch("bernstein.cli.utils.errors.console"),
        pytest.raises(SystemExit) as exc,
    ):
        if from_seed:
            seed = tmp_path / "bernstein.yaml"
            seed.write_text("goal: say hello\ncli: codex\n", encoding="utf-8")
            bootstrap_from_seed(seed, tmp_path)
        else:
            bootstrap_from_goal(goal="say hello", workdir=tmp_path, cli="codex")

    assert exc.value.code == 3
    preflight.assert_not_called()
    server.assert_not_called()
    spawner.assert_not_called()
    watchdog.assert_not_called()
