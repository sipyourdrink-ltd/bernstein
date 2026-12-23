"""Warnings for misspelt role and adapter names, and the ``--cli`` suggestion."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from functools import partial
from importlib.metadata import entry_points
from pathlib import Path
from unittest.mock import MagicMock

import click
import pytest
import yaml
from click.testing import CliRunner

from bernstein.adapters import registry
from bernstein.adapters.claude import ClaudeCodeAdapter
from bernstein.agents.agency_provider import AgencyProvider
from bernstein.cli.commands.acp_cmd import acp_group
from bernstein.cli.helpers import SuggestingChoice, adapter_cli_choice
from bernstein.core.config import name_suggestions
from bernstein.core.config.seed import SeedError
from bernstein.core.config.seed_parser import parse_launch_seed, parse_seed
from bernstein.core.orchestration.bootstrap import _start_watchdog, bootstrap_from_goal, bootstrap_from_seed
from bernstein.core.server.server_launch import _start_server, _start_spawner
from bernstein.core.server.server_supervisor import supervised_server
from tests.unit.test_seed_launch_policy import launches as launches
from tests.unit.test_server_seed_selection import launch_harness as launch_harness

_LOGGER = "bernstein.core.config.name_suggestions"

_needs_permissions = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind the test user"
)


@pytest.fixture(autouse=True)
def _nothing_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the Agency catalog and the skill plugins of the machine that runs the tests."""
    monkeypatch.setattr(AgencyProvider, "default_cache_path", lambda: tmp_path / "agency")
    monkeypatch.setattr(name_suggestions, "entry_points", lambda *, group: [])


def _seed(tmp_path: Path, body: str) -> Path:
    seed = tmp_path / "bernstein.yaml"
    seed.write_text("goal: ship it\n" + body, encoding="utf-8")
    return seed


def _warnings(tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str, workdir: Path | None = None) -> list[str]:
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        parse_launch_seed(_seed(tmp_path, body), workdir=workdir or tmp_path)
    return [record.getMessage() for record in caplog.records if record.name == _LOGGER]


@pytest.mark.parametrize(
    ("body", "field", "written", "meant"),
    [
        ("role_model_policy:\n  bakcend:\n    model: opus\n", "role_model_policy", "bakcend", "backend"),
        ("team: [bakcend, qa, bakcend]\n", "team", "bakcend", "backend"),
        (
            "role_model_policy:\n  backend:\n    cli: clude\n",
            "role_model_policy.backend.cli",
            "clude",
            "claude",
        ),
        # An alias of the adapter, not its name in the registry.
        (
            "role_model_policy:\n  backend:\n    cli: anthropc\n",
            "role_model_policy.backend.cli",
            "anthropc",
            "anthropic",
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
    parsed = parse_launch_seed(seed, workdir=tmp_path)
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


def _role_template(root: Path, role: str, kind: str = "roles") -> None:
    directory = root / "templates" / kind / role
    directory.mkdir(parents=True)
    if kind == "roles":
        (directory / "system_prompt.md").write_text("You are a specialist.\n", "utf-8")
    else:
        (directory / "SKILL.md").write_text(f"---\nname: {role}\ndescription: A specialist.\n---\nDo it.\n", "utf-8")


@pytest.mark.parametrize("kind", ["roles", "skills"])
def test_project_role_counts_as_known(tmp_path: Path, caplog: pytest.LogCaptureFixture, kind: str) -> None:
    _role_template(tmp_path, "backends", kind)
    assert _warnings(tmp_path, caplog, "team: [backends]\n") == []
    assert _warnings(tmp_path, caplog, "team: [bakcends]\n") == [
        "Unknown name 'bakcends' in team of the seed file; did you mean 'backends'?"
    ]


@pytest.mark.parametrize("inside", ["roles/{}", "roles/{}/system_prompt.md", "skills/{}", "skills/{}/SKILL.md"])
def test_directory_without_a_prompt_is_no_role(tmp_path: Path, caplog: pytest.LogCaptureFixture, inside: str) -> None:
    """It neither hides a misspelling nor is suggested for one, also when a directory stands in place of the file."""
    for name in ("bakcend", "release-notes"):
        (tmp_path / "templates" / inside.format(name)).mkdir(parents=True)
    assert _warnings(tmp_path, caplog, "team: [bakcend, release-note]\n") == [
        "Unknown name 'bakcend' in team of the seed file; did you mean 'backend'?"
    ]


@pytest.fixture
def agency(tmp_path: Path) -> Path:
    """A downloaded Agency catalog with the roles ``backends`` and ``finance``, and an empty division."""
    root = tmp_path / "agency"
    for division in ("backends_team", "finance", "bakcend"):
        (root / division).mkdir(parents=True)
    for division, name in (("backends_team", "Persona"), ("finance", "Cedar Security Auditor")):
        agent = f"---\nname: {name}\ndescription: A specialist.\n---\nDo it.\n"
        (root / division / "agent.md").write_text(agent, "utf-8")
    return root


@pytest.mark.usefixtures("agency")
def test_role_of_the_downloaded_agency_catalog_is_known(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    body = "team: [{0}]\nrole_model_policy:\n  {0}:\n    model: opus\n"
    assert _warnings(tmp_path, caplog, body.format("backends")) == []
    assert _warnings(tmp_path, caplog, "team: [bakcend, backendsx, finace]\n") == [
        "Unknown name 'bakcend' in team of the seed file; did you mean 'backend'?",
        "Unknown name 'backendsx' in team of the seed file; did you mean 'backends'?",
        "Unknown name 'finace' in team of the seed file; did you mean 'finance'?",
    ]


@pytest.mark.usefixtures("agency")
def test_no_logger_names_an_agent_of_the_agency_catalog(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    seed = tmp_path / "bernstein.yaml"
    seed.write_text("goal: ship it\nteam: [bakcend]\n", "utf-8")
    with caplog.at_level(logging.DEBUG):
        parse_launch_seed(seed, workdir=tmp_path)
    assert "'bakcend'" in caplog.text
    assert "Cedar" not in caplog.text


@_needs_permissions
@pytest.mark.parametrize(
    ("locked", "checked"), [("backends_team/agent.md", True), ("backends_team", False), ("", False)]
)
def test_unreadable_agency_catalog_never_rejects_or_misjudges_a_seed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, agency: Path, locked: str, checked: bool
) -> None:
    caplog.set_level(logging.DEBUG)
    (agency / locked).chmod(0o000)
    try:
        seed = _seed(tmp_path, "team: [backends, bakcend]\nrole_model_policy:\n  qa:\n    cli: clude\n")
        parse_launch_seed(seed, workdir=tmp_path)
    finally:
        (agency / locked).chmod(0o755)
    messages = [record.getMessage() for record in caplog.records if record.name == _LOGGER]
    # The error names a directory of the user, the log does not.
    skipped = [] if checked else ["Names in the seed file not checked: PermissionError"]
    assert messages[: len(skipped)] == skipped
    named = [message.split("'")[1] for message in messages[len(skipped) :]]
    assert named == (["bakcend", "clude"] if checked else ["clude"])


@pytest.mark.parametrize("written", ["backend-e\u0301quipe", "Backend-\u00e9quipe"])
def test_role_the_file_system_finds_is_silent(tmp_path: Path, caplog: pytest.LogCaptureFixture, written: str) -> None:
    """macOS finds the directory under either spelling, Linux under neither."""
    _role_template(tmp_path, "backend-\u00e9quipe")
    found = (tmp_path / "templates" / "roles" / written).is_dir()
    messages = _warnings(tmp_path, caplog, f"team: [{written}]\nrole_model_policy:\n  {written}:\n    model: opus\n")
    assert len(messages) == (0 if found else 2)


@_needs_permissions
def test_role_the_file_system_finds_is_silent_when_its_directory_is_locked(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _role_template(tmp_path, "backends")
    role = tmp_path / "templates" / "roles" / "backends"
    found = (role.parent / "Backends").is_dir()
    role.chmod(0o000)
    try:
        messages = _warnings(tmp_path, caplog, "team: [Backends]\n")
    finally:
        role.chmod(0o755)
    assert len(messages) == (0 if found else 1)


def test_name_that_no_file_can_have_does_not_stop_the_check(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert _warnings(tmp_path, caplog, 'team: ["ui\\0ux", bakcend]\n') == [
        "Unknown name 'bakcend' in team of the seed file; did you mean 'backend'?"
    ]


def test_policy_entry_is_compared_exactly_on_every_file_system(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The policy of ``Backend`` never applies to the role ``backend``."""
    assert _warnings(tmp_path, caplog, "role_model_policy:\n  Backend:\n    model: opus\n") == [
        "Unknown name 'Backend' in role_model_policy of the seed file; did you mean 'backend'?"
    ]


@pytest.mark.parametrize(
    ("source", "plugins", "checked"),
    [
        ("agent_catalog: ./agents\n", [], False),
        ("catalogs:\n  - {name: ours, type: generic, path: ./agents}\n", [], False),
        ("", ["a-skill-plugin"], False),
        ("catalogs:\n  - {name: agency, type: agency}\n", [], True),
        ("", [], True),
    ],
)
def test_roles_are_not_judged_when_a_run_may_load_more_of_them(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    plugins: list[str],
    checked: bool,
) -> None:
    monkeypatch.setattr(name_suggestions, "entry_points", lambda *, group: plugins)
    messages = _warnings(tmp_path, caplog, f"team: [backends]\nrole_model_policy:\n  qa:\n    cli: clude\n{source}")
    assert [message.split("'")[1] for message in messages] == (["backends", "clude"] if checked else ["clude"])


def test_broken_metadata_of_an_installed_package_never_rejects_a_seed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry.selectable_adapter_names()  # entry-point adapters are discovered once
    metadata = tmp_path / "packages" / "example-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: example\nVersion: 1.0\n", "utf-8")
    (metadata / "entry_points.txt").write_bytes(b"\xff")
    monkeypatch.syspath_prepend(tmp_path / "packages")
    monkeypatch.setattr(name_suggestions, "entry_points", entry_points)
    # Roles that a skill plugin adds are unknown then; adapter names are still checked.
    assert _warnings(tmp_path, caplog, "team: [bakcend]\nrole_model_policy:\n  qa:\n    cli: clude\n") == [
        "Unknown name 'clude' in role_model_policy.qa.cli of the seed file; did you mean 'claude'?"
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


@pytest.mark.parametrize("value", ["my-agent-3", "MY-AGENT-3"])
def test_suggestion_ignores_letter_case_as_the_choice_does(value: str) -> None:
    choice = SuggestingChoice(["My-Agent-2"], case_sensitive=False)
    result = CliRunner().invoke(click.Command("probe", params=[click.Option(["--cli"], type=choice)]), ["--cli", value])
    assert result.exit_code == 2
    assert "Did you mean 'My-Agent-2'?" in result.output


def test_unknown_cli_value_with_no_close_match_gets_no_suggestion() -> None:
    result = CliRunner().invoke(_probe, ["--cli", "zzzzzzzz"])
    assert result.exit_code == 2
    assert "Did you mean" not in result.output


def test_seed_in_a_subdirectory_sees_the_project_role_templates(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _role_template(tmp_path, "backends")
    (tmp_path / "configs").mkdir()
    assert _warnings(tmp_path / "configs", caplog, "team: [backends]\n", workdir=tmp_path) == []


def _launch(
    launch: Callable[..., object], tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Return the warnings of *launch* for a project whose seed is in a subdirectory, started from elsewhere."""
    project = tmp_path / "project"
    _role_template(project, "backends")
    (project / ".sdd" / "runtime").mkdir(parents=True)
    (project / "configs").mkdir()
    seed = _seed(project / "configs", "team: [backends, bakcends]\n")
    child = MagicMock(pid=1, **{"wait.side_effect": subprocess.TimeoutExpired("child", 1)})
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: child)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        launch(workdir=project, port=8052, seed_path=seed)
    return [record.getMessage() for record in caplog.records if record.name == _LOGGER]


@pytest.mark.usefixtures("launches")
@pytest.mark.parametrize(
    "launch",
    [
        pytest.param(bootstrap_from_seed, id="seed"),
        pytest.param(partial(bootstrap_from_goal, goal="ship it"), id="goal"),
    ],
)
def test_run_warns_once_and_knows_the_project_role_templates(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, launch: Callable[..., object]
) -> None:
    assert _launch(launch, tmp_path, caplog, monkeypatch) == [
        "Unknown name 'bakcends' in team of the seed file; did you mean 'backends'?"
    ]


@pytest.mark.usefixtures("launches")
@pytest.mark.parametrize(
    "launch",
    [
        pytest.param(supervised_server, id="supervised server"),
        pytest.param(_start_server, id="server"),
        pytest.param(_start_spawner, id="spawner"),
        pytest.param(_start_watchdog, id="watchdog"),
        pytest.param(lambda *, seed_path, **_: parse_seed(seed_path), id="any other reader"),
    ],
)
def test_later_readers_of_the_seed_do_not_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, launch: Callable[..., object]
) -> None:
    """They run in other threads and processes, and most do not know the directory of the run."""
    assert _launch(launch, tmp_path, caplog, monkeypatch) == []


@_needs_permissions
@pytest.mark.parametrize(
    ("locked", "mode", "checked"),
    [
        ("templates", 0o000, False),
        ("templates/roles", 0o111, False),
        ("templates/skills", 0o111, False),
        ("templates/roles/backends", 0o000, True),
    ],
)
def test_unreadable_templates_never_reject_or_misjudge_a_seed(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    locked: str,
    mode: int,
    checked: bool,
) -> None:
    # Python 3.14 behaviour on every version: an unreadable directory looks missing.
    monkeypatch.setattr(Path, "is_dir", lambda self, **_: os.path.isdir(self))
    _role_template(tmp_path, "backends")
    _role_template(tmp_path, "audits", "skills")
    (tmp_path / locked).chmod(mode)
    try:
        messages = _warnings(
            tmp_path, caplog, "team: [bakcends, backends]\nrole_model_policy:\n  qa:\n    cli: clude\n"
        )
    finally:
        (tmp_path / locked).chmod(0o755)
    # Roles cannot be judged unless every template directory can be listed; adapter names still are.
    assert [message.split("'")[1] for message in messages] == (["bakcends", "clude"] if checked else ["clude"])


@_needs_permissions
@pytest.mark.parametrize("holder", [".bernstein", "shared"])
def test_templates_that_must_not_be_entered_do_not_count_as_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, holder: str
) -> None:
    # Python 3.14 behaviour on every version, as above.
    monkeypatch.setattr(Path, "is_dir", lambda self, **_: os.path.isdir(self))
    _role_template(tmp_path / holder, "backends")
    if holder == "shared":
        (tmp_path / "templates").symlink_to(tmp_path / holder / "templates")
    assert _warnings(tmp_path, caplog, "team: [backends]\n") == []
    (tmp_path / holder).chmod(0o000)
    try:
        assert _warnings(tmp_path, caplog, "team: [backends]\n") == []
    finally:
        (tmp_path / holder).chmod(0o755)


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
        parse_launch_seed(seed, workdir=tmp_path)
    for value in ("private-marker", "bakcend", "clude"):
        assert value not in caplog.text


@pytest.fixture
def fresh_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry of its own for the test, before any lookup was made."""
    registry.selectable_adapter_names()  # entry-point adapters are discovered once
    monkeypatch.setattr(registry, "_ADAPTERS", dict(registry._ADAPTERS))
    monkeypatch.setattr(registry, "_PROVIDER_ALIAS_TABLE", {})
    monkeypatch.setattr(registry, "_provider_aliases_built", False)


@pytest.mark.usefixtures("fresh_registry")
def test_conflicting_adapter_aliases_never_reject_a_seed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A subclass inherits the aliases of its parent. The first spawn reports that, not the seed."""

    class _InHouseAdapter(ClaudeCodeAdapter):
        pass

    registry.register_adapter("in-house", _InHouseAdapter)
    assert _warnings(tmp_path, caplog, "role_model_policy:\n  qa:\n    cli: claude\n  backend:\n    cli: clude\n") == [
        "Unknown name 'clude' in role_model_policy.backend.cli of the seed file; did you mean 'claude'?"
    ]
    with pytest.raises(ValueError, match="claimed by both"):
        registry.adapter_name_for_provider("claude", "")


@pytest.mark.usefixtures("fresh_registry")
def test_adapter_registered_after_the_seed_loads_keeps_its_aliases(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class _InHouseAdapter(ClaudeCodeAdapter):
        provides = ("in-house-alias",)

    assert _warnings(tmp_path, caplog, "role_model_policy:\n  qa:\n    cli: claude\n  backend:\n    cli: clude\n")
    registry.register_adapter("in-house", _InHouseAdapter)
    assert registry.adapter_name_for_provider("in-house-alias", "") == "in-house"


@pytest.mark.usefixtures("fresh_registry")
def test_effect_free_lookup_agrees_with_a_spawn_after_later_registrations() -> None:
    """A spawn keeps the alias table that the first one built."""

    class _InHouseAdapter(ClaudeCodeAdapter):
        provides = ("in-house-alias",)

    class _RenamedAdapter(ClaudeCodeAdapter):
        provides = ("renamed-alias",)

    registry.register_adapter("in-house", _InHouseAdapter)
    assert registry.provider_name_resolves("in-house-alias")
    assert registry.adapter_name_for_provider("in-house-alias", "") == "in-house"
    registry.register_adapter("in-house", _RenamedAdapter)
    names = ("in-house", "in-house-alias", "renamed-alias")
    spawned = [registry.adapter_name_for_provider(name, "") is not None for name in names]
    assert [registry.provider_name_resolves(name) for name in names] == spawned == [True, True, False]


@pytest.mark.usefixtures("fresh_registry")
def test_adapter_with_malformed_aliases_never_rejects_a_seed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    class _MalformedAdapter(ClaudeCodeAdapter):
        provides = 5  # type: ignore[assignment]

    registry.register_adapter("malformed", _MalformedAdapter)
    assert _warnings(tmp_path, caplog, "role_model_policy:\n  backend:\n    cli: clude\n") == []


@pytest.mark.usefixtures("fresh_registry")
def test_adapter_that_a_spawn_would_refuse_is_not_suggested(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A spawn looks names up in lower case, so it never finds one registered with a capital."""

    class _InHouseAdapter(ClaudeCodeAdapter):
        provides = ()

    registry.register_adapter("In-house-agent", _InHouseAdapter)
    assert not registry.provider_name_resolves("In-house-agent")
    assert name_suggestions.closest_name("in-house-agen", ["In-house-agent"]) == "In-house-agent"
    assert _warnings(tmp_path, caplog, "role_model_policy:\n  backend:\n    cli: in-house-agen\n") == []


@pytest.mark.usefixtures("fresh_registry")
def test_no_logger_prints_a_long_cli_value_whole(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    registry.register_adapter("in-house-" + "a" * 110, ClaudeCodeAdapter)
    value = "in-house-" + "a" * 110 + "-private"
    caplog.set_level(logging.DEBUG)
    assert len(_warnings(tmp_path, caplog, f"role_model_policy:\n  backend:\n    cli: {value}\n")) == 1
    assert value not in caplog.text


@pytest.mark.parametrize(
    "hostile",
    ["a\nWARNING forged", "a\x1b[31m", "a\u202eb\u2066c", "a\u200bb", "x" * 100_000],
    ids=["newline", "terminal code", "direction marks", "zero-width space", "very long"],
)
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
        parse_launch_seed(path, workdir=tmp_path)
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


def test_effect_free_lookup_gives_the_answer_of_a_spawn() -> None:
    names = {*_accepted_spellings(), *registry._ADAPTERS, "generic", " Claude ", "clude", ""}
    for name in sorted(names):
        assert registry.provider_name_resolves(name) is (registry.adapter_name_for_provider(name, "") is not None), name
