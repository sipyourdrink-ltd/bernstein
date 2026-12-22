"""Warnings for misspelt role and adapter names, and the ``--cli`` suggestion."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import click
import pytest
import yaml
from click.testing import CliRunner

from bernstein.adapters import registry
from bernstein.adapters.claude import ClaudeCodeAdapter
from bernstein.cli.commands.acp_cmd import acp_group
from bernstein.cli.helpers import adapter_cli_choice
from bernstein.core.config.seed import SeedError
from bernstein.core.config.seed_parser import parse_launch_seed, parse_seed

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


def _role_template(root: Path, role: str) -> None:
    directory = root / "templates" / "roles" / role
    directory.mkdir(parents=True)
    (directory / "system_prompt.md").write_text("You are a specialist.\n", "utf-8")


def test_project_role_template_counts_as_known(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _role_template(tmp_path, "backends")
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


def test_seed_in_a_subdirectory_sees_the_project_role_templates(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _role_template(tmp_path, "backends")
    (tmp_path / "configs").mkdir()
    monkeypatch.chdir(tmp_path)
    assert _warnings(tmp_path / "configs", caplog, "team: [backends]\n") == []


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind the test user"
)
@pytest.mark.parametrize(
    ("locked", "mode"),
    [
        ("templates/roles", 0o111),
        ("templates/roles", 0o444),
        ("templates/roles/backends", 0o000),
        ("templates", 0o000),
    ],
)
@pytest.mark.parametrize("team", ["bakcend", "backends"])
def test_unreadable_templates_never_reject_or_misjudge_a_seed(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    locked: str,
    mode: int,
    team: str,
) -> None:
    # Python 3.14 behaviour on every version: an unreadable directory looks missing.
    monkeypatch.setattr(Path, "is_dir", lambda self, **_: os.path.isdir(self))
    _role_template(tmp_path, "backends")
    (tmp_path / locked).chmod(mode)
    try:
        messages = _warnings(tmp_path, caplog, f"team: [{team}]\nrole_model_policy:\n  qa:\n    cli: clude\n")
    finally:
        (tmp_path / locked).chmod(0o755)
    # Roles cannot be judged without the templates; adapter names still are.
    assert messages == ["Unknown name 'clude' in role_model_policy.qa.cli of the seed file; did you mean 'claude'?"]


@pytest.mark.parametrize(
    "invalid",
    [
        "evolution_enabled: invalid",
        "data_class: invalid",
        "smtp: invalid",
        "cells: 0",
        "hash_profile: invalid",
    ],
)
def test_rejected_seed_logs_none_of_its_values(tmp_path: Path, caplog: pytest.LogCaptureFixture, invalid: str) -> None:
    seed = tmp_path / "bernstein.yaml"
    seed.write_text(
        "goal: ok\nteam: [bakcend]\nrole_model_policy:\n  private-marker:\n    cli: clude\n"
        f"  bakcend:\n    model: opus\n{invalid}\n",
        "utf-8",
    )
    caplog.set_level(logging.DEBUG)
    with pytest.raises(SeedError):
        parse_launch_seed(seed)
    for value in ("private-marker", "bakcend", "clude"):
        assert value not in caplog.text


def test_conflicting_adapter_aliases_never_reject_a_seed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subclass inherits the aliases of its parent, so resolving any name raises."""

    class _InHouseAdapter(ClaudeCodeAdapter):
        pass

    monkeypatch.setattr(registry, "_ADAPTERS", {**registry._ADAPTERS, "in-house": _InHouseAdapter})
    monkeypatch.setattr(registry, "_PROVIDER_ALIAS_TABLE", {})
    monkeypatch.setattr(registry, "_provider_aliases_built", False)
    with pytest.raises(ValueError, match="claimed by both"):
        registry.adapter_name_for_provider("claude", "")

    body = "team: [bakcend]\nrole_model_policy:\n  qa:\n    cli: claude\n  backend:\n    cli: clude\n"
    assert _warnings(tmp_path, caplog, body) == [
        "Unknown name 'bakcend' in team of the seed file; did you mean 'backend'?"
    ]


@pytest.mark.parametrize("hostile", ["a\nWARNING forged", "a\x1b[31m", "a\u202eb\u2066c", "a\u200bb", "x" * 100_000])
def test_logged_seed_values_stay_on_one_bounded_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, hostile: str
) -> None:
    _role_template(tmp_path, "back\u202eends")
    seed = {
        "goal": "ok",
        "team": ["back\u202eend"],
        "role_model_policy": {hostile: {"cli": "clude\n"}},
    }
    path = tmp_path / "bernstein.yaml"
    path.write_text(yaml.safe_dump(seed), "utf-8")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        parse_seed(path)
    messages = [record.getMessage() for record in caplog.records if record.name == _LOGGER]
    assert len(messages) == 2
    assert all(message.isprintable() and len(message) < 400 for message in messages)


def _accepted_spellings() -> list[str]:
    registry.adapter_name_for_provider("claude", "")  # builds the alias table
    names = {*registry._PROVIDER_ALIAS_TABLE, *registry.selectable_adapter_names(), "auto"}
    return sorted(names | {"openai-agents", "Claude", "' claude '"})


def test_every_value_the_spawner_accepts_is_silent(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    body = "role_model_policy:\n" + "".join(
        f"  role-{index:03d}-x:\n    cli: {value}\n" for index, value in enumerate(_accepted_spellings())
    )
    assert [m for m in _warnings(tmp_path, caplog, body) if ".cli of the seed file" in m] == []
