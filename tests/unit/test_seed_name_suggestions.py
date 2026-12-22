"""Warnings for misspelt role and adapter names, and the ``--cli`` suggestion."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import click
import pytest
from click.testing import CliRunner

from bernstein.cli.commands.acp_cmd import acp_group
from bernstein.cli.helpers import adapter_cli_choice
from bernstein.core.config.seed_parser import parse_seed

if TYPE_CHECKING:
    from pathlib import Path

_LOGGER = "bernstein.core.config.name_suggestions"


def _warnings(tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str) -> list[str]:
    seed = tmp_path / "bernstein.yaml"
    seed.write_text("goal: ship it\n" + body, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        parse_seed(seed)
    return [record.getMessage() for record in caplog.records if record.name == _LOGGER]


@pytest.mark.parametrize(
    ("body", "field", "written", "meant"),
    [
        ("role_model_policy:\n  bakcend:\n    model: opus\n", "role_model_policy", "bakcend", "backend"),
        ("team: [bakcend, qa]\n", "team", "bakcend", "backend"),
        (
            "role_model_policy:\n  backend:\n    cli: clude\n",
            "role_model_policy.backend.cli",
            "clude",
            "claude",
        ),
    ],
)
def test_misspelt_name_is_named_with_its_suggestion(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str, field: str, written: str, meant: str
) -> None:
    assert _warnings(tmp_path, caplog, body) == [
        f"Unknown name {written!r} in {field} of the seed file; did you mean {meant!r}?"
    ]


def test_warning_leaves_the_parsed_values_as_written(tmp_path: Path) -> None:
    seed = tmp_path / "bernstein.yaml"
    seed.write_text("goal: ship it\nteam: [bakcend]\nrole_model_policy:\n  bakcend:\n    cli: clude\n", "utf-8")
    parsed = parse_seed(seed)
    assert parsed.team == ["bakcend"]
    assert list(parsed.role_model_policy or {}) == ["bakcend"]
    assert (parsed.role_model_policy or {})["bakcend"]["cli"] == "clude"


@pytest.mark.parametrize(
    "body",
    [
        "team: [backend, qa, ci-fixer, data]\n",
        "team: [data-engineer, devsecops, release-captain]\n",
        "role_model_policy:\n  default:\n    cli: auto\n  qa:\n    cli: codex\n",
        "role_model_policy:\n  backend:\n    cli: my-inhouse-agent\n    model: opsu\n",
    ],
)
def test_known_and_unrelated_names_are_silent(tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str) -> None:
    assert _warnings(tmp_path, caplog, body) == []


def test_project_role_template_counts_as_known(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "templates" / "roles" / "backends").mkdir(parents=True)
    assert _warnings(tmp_path, caplog, "team: [backends]\n") == []
    assert _warnings(tmp_path, caplog, "team: [bakcends]\n") == [
        "Unknown name 'bakcends' in team of the seed file; did you mean 'backends'?"
    ]


@click.command()
@click.option("--cli", type=adapter_cli_choice())
def _probe(cli: str | None) -> None:
    click.echo(cli)


@pytest.mark.parametrize(("command", "args"), [(_probe, ["--cli", "clude"]), (acp_group, ["--cli", "clude"])])
def test_unknown_cli_value_suggests_the_closest_adapter(command: click.Command, args: list[str]) -> None:
    result = CliRunner().invoke(command, args)
    assert result.exit_code == 2
    assert "Did you mean 'claude'?" in result.output


def test_unknown_cli_value_with_no_close_match_gets_no_suggestion() -> None:
    result = CliRunner().invoke(_probe, ["--cli", "zzzzzzzz"])
    assert result.exit_code == 2
    assert "Did you mean" not in result.output
