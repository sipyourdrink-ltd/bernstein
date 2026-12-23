"""Warnings for misspelt role names in a seed, and suggestions in the errors for an unknown adapter."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from functools import cached_property, partial
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import click
import pytest
import yaml
from click.testing import CliRunner

from bernstein.adapters import registry
from bernstein.adapters.claude import ClaudeCodeAdapter
from bernstein.agents.agency_provider import AgencyProvider
from bernstein.cli import run_bootstrap, run_preflight
from bernstein.cli.commands.acp_cmd import acp_group
from bernstein.cli.helpers import adapter_cli_choice
from bernstein.core.config import name_suggestions
from bernstein.core.config.seed import SeedError
from bernstein.core.config.seed_parser import parse_launch_seed, parse_seed
from bernstein.core.orchestration import preflight
from bernstein.core.orchestration.bootstrap import _start_watchdog, bootstrap_from_goal, bootstrap_from_seed
from bernstein.core.server.server_launch import _start_server, _start_spawner
from bernstein.core.server.server_supervisor import supervised_server
from tests.unit.test_issue_3255_plan_only_honors_plan_file import _run_impl_environment
from tests.unit.test_seed_launch_policy import launches as launches
from tests.unit.test_server_seed_selection import launch_harness as launch_harness

_LOGGER = "bernstein.core.config.name_suggestions"

_needs_permissions = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind the test user"
)


@pytest.fixture(autouse=True)
def _nothing_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the Agency catalog and the plugins of the machine that runs the tests."""
    monkeypatch.setattr(AgencyProvider, "default_cache_path", lambda: tmp_path / "agency")
    registry.selectable_adapter_names()  # adapter plugins are loaded once, so not without the real entry points
    monkeypatch.setattr(registry, "entry_points", lambda *, group: [])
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
    ],
)
def test_misspelt_name_is_named_with_its_suggestion(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str, field: str, written: str, meant: str
) -> None:
    assert _warnings(tmp_path, caplog, body) == [
        f"Unknown role {written!r} in {field} of the seed file; did you mean {meant!r}?"
    ]


def test_misspelt_name_in_the_team_manifest_is_reported_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "templates" / "teams").mkdir(parents=True)
    (tmp_path / "templates" / "teams" / "mine.toml").write_text(
        'name = "mine"\nversion = "1.0.0"\n[[roles]]\nrole = "bakcend"\n[roles.model_policy]\nmodel = "opus"\n', "utf-8"
    )
    body = "team_manifest: mine\nrole_model_policy:\n  fronted:\n    model: opus\n"
    assert _warnings(tmp_path, caplog, body) == [
        "Unknown role 'bakcend' in the team manifest; did you mean 'backend'?",
        "Unknown role 'fronted' in role_model_policy of the seed file; did you mean 'frontend'?",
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
        "Unknown role 'bakcends' in team of the seed file; did you mean 'backends'?"
    ]


@pytest.mark.parametrize("inside", ["roles/{}", "roles/{}/system_prompt.md", "skills/{}", "skills/{}/SKILL.md"])
def test_directory_without_a_prompt_is_no_role(tmp_path: Path, caplog: pytest.LogCaptureFixture, inside: str) -> None:
    """It neither hides a misspelling nor is suggested for one, also when a directory stands in place of the file."""
    for name in ("bakcend", "release-notes"):
        (tmp_path / "templates" / inside.format(name)).mkdir(parents=True)
    assert _warnings(tmp_path, caplog, "team: [bakcend, release-note]\n") == [
        "Unknown role 'bakcend' in team of the seed file; did you mean 'backend'?"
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
        "Unknown role 'bakcend' in team of the seed file; did you mean 'backend'?",
        "Unknown role 'backendsx' in team of the seed file; did you mean 'backends'?",
        "Unknown role 'finace' in team of the seed file; did you mean 'finance'?",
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
        seed = _seed(tmp_path, "team: [backends, bakcend]\n")
        parse_launch_seed(seed, workdir=tmp_path)
    finally:
        (agency / locked).chmod(0o755)
    messages = [record.getMessage() for record in caplog.records if record.name == _LOGGER]
    # The error names a directory of the user, the log does not.
    assert messages == (
        ["Unknown role 'bakcend' in team of the seed file; did you mean 'backend'?"]
        if checked
        else ["Role names in the seed file not checked: PermissionError"]
    )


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
        "Unknown role 'bakcend' in team of the seed file; did you mean 'backend'?"
    ]


def test_policy_entry_is_compared_exactly_on_every_file_system(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The policy of ``Backend`` never applies to the role ``backend``."""
    assert _warnings(tmp_path, caplog, "role_model_policy:\n  Backend:\n    model: opus\n") == [
        "Unknown role 'Backend' in role_model_policy of the seed file; did you mean 'backend'?"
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
    messages = _warnings(tmp_path, caplog, f"team: [backends]\n{source}")
    assert [message.split("'")[1] for message in messages] == (["backends"] if checked else [])


def test_broken_metadata_of_an_installed_package_never_rejects_a_seed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = tmp_path / "packages" / "example-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: example\nVersion: 1.0\n", "utf-8")
    (metadata / "entry_points.txt").write_bytes(b"\xff")
    monkeypatch.syspath_prepend(tmp_path / "packages")
    monkeypatch.setattr(name_suggestions, "entry_points", entry_points)
    # Whether a skill plugin adds roles is unknown then.
    assert _warnings(tmp_path, caplog, "team: [bakcend]\n") == []


@click.command()
@click.option("--cli", type=adapter_cli_choice())
def _probe(cli: str | None) -> None:
    click.echo(cli)


@pytest.mark.parametrize("command", [_probe, acp_group])
@pytest.mark.parametrize("value", ["clude", "CLUDE"])
def test_unknown_cli_value_suggests_the_closest_adapter(command: click.Command, value: str) -> None:
    result = CliRunner().invoke(command, ["--cli", value])
    assert result.exit_code == 2
    assert "Did you mean 'claude'?" in result.output


# No resemblance; aliases of codex, gemini and pydantic_ai that look like another adapter; a removed adapter.
@pytest.mark.parametrize("value", ["zzzzzzzz", "openai", "gpt", "google", "clai", "cloudflare"])
def test_cli_value_that_is_no_misspelling_gets_no_suggestion(value: str) -> None:
    result = CliRunner().invoke(_probe, ["--cli", value])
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
        "Unknown role 'bakcends' in team of the seed file; did you mean 'backends'?"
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
        messages = _warnings(tmp_path, caplog, "team: [bakcends, backends]\n")
    finally:
        (tmp_path / locked).chmod(0o755)
    # Roles cannot be judged unless every template directory can be listed.
    assert [message.split("'")[1] for message in messages] == (["bakcends"] if checked else [])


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


@pytest.mark.parametrize(
    "written",
    ["back\nend", "back\x1bend", "back\u202eend", "back\u200bend", "x" * 199],
    ids=["newline", "terminal code", "direction mark", "zero-width space", "very long"],
)
def test_logged_seed_values_stay_on_one_bounded_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    monkeypatch.setattr(name_suggestions, "KNOWN_ROLES", {"backend", "x" * 200})
    _role_template(tmp_path, "front\u202eends")
    seed = {"goal": "ok", "team": ["front\u202eend", written], "role_model_policy": {written: {"model": "opus"}}}
    path = tmp_path / "bernstein.yaml"
    path.write_text(yaml.safe_dump(seed), "utf-8")
    with caplog.at_level(logging.DEBUG):
        parse_launch_seed(path, workdir=tmp_path)
    messages = [record.getMessage() for record in caplog.records if record.name == _LOGGER]
    assert len(messages) == 3
    assert all(message.isprintable() and len(message) < 300 for message in messages)
    assert written not in caplog.text


def _run(monkeypatch: pytest.MonkeyPatch, *args: str) -> str:
    """Return what ``bernstein run`` prints when it refuses to start and only ``codex`` is installed."""
    monkeypatch.setattr(preflight.shutil, "which", lambda name, **_: f"/bin/{name}" if name == "codex" else None)
    check = run_preflight._abort_if_no_cli_adapter
    with _run_impl_environment(), monkeypatch.context() as patched:
        patched.setattr(run_bootstrap, "_abort_if_no_cli_adapter", check)
        result = CliRunner().invoke(run_bootstrap.run, ["--auto-approve", *args])
    assert result.exit_code == 1, result.output
    return " ".join(result.output.split())


@pytest.mark.parametrize(
    ("cli", "program", "suggestion"),
    [
        ("clude", "clude", "Did you mean 'claude'? If not, install: See documentation for 'clude'"),
        ("zzzzzzzz", "zzzzzzzz", None),
        # An alias of an adapter, and an adapter, that are not installed.
        ("anthropic", "claude", None),
        ("gemini", "gemini", None),
        ("cloudflare", "cloudflare", None),
    ],
)
def test_run_suggests_the_adapter_that_was_probably_meant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launches: Any, cli: str, program: str, suggestion: str | None
) -> None:
    seed = _seed(tmp_path, f"cli: codex\nrole_model_policy:\n  backend:\n    cli: {cli}\n")
    output = _run(monkeypatch, "--seed", str(seed))
    assert f"'{program}' not found in PATH" in output
    assert suggestion in output if suggestion else "Did you mean" not in output
    assert "install: " in output.lower()
    assert not launches.launches


def test_run_suggests_an_adapter_for_a_misspelt_plan_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = tmp_path / "plan.yaml"
    plan.write_text("name: p\nstages:\n  - name: s\n    steps:\n      - title: t\n        cli: clude\n", "utf-8")
    monkeypatch.setattr(preflight.shutil, "which", lambda name, **_: f"/bin/{name}" if name == "codex" else None)
    with pytest.raises(SystemExit):
        run_preflight._abort_if_no_cli_adapter(cli="codex", plan_file=plan)
    captured = capsys.readouterr()
    assert "Did you mean 'claude'?" in captured.out + captured.err


@pytest.fixture
def fresh_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry of its own for the test, before any lookup was made."""
    monkeypatch.setattr(registry, "_ADAPTERS", dict(registry._ADAPTERS))
    monkeypatch.setattr(registry, "_PROVIDER_ALIAS_TABLE", {})
    monkeypatch.setattr(registry, "_provider_aliases_built", False)


@pytest.mark.usefixtures("fresh_registry")
def test_every_suggested_adapter_is_one_that_a_spawn_accepts() -> None:
    class _InHouseAdapter(ClaudeCodeAdapter):
        provides = ("in-house-alias",)

    registry.register_adapter("Zz-inhouse-agent", _InHouseAdapter)
    registry.register_adapter("in-house", _InHouseAdapter)
    assert registry.closest_adapter_name("in-huose") == "in-house"
    assert registry.closest_adapter_name("zz-inhouse-agen") != "Zz-inhouse-agent"
    registry._build_provider_alias_table()
    names = {*registry._PROVIDER_ALIAS_TABLE, *registry._ADAPTERS, "auto", "generic", ""}
    assert not any(registry.closest_adapter_name(name.lower()) for name in names - {"Zz-inhouse-agent", "auto"})
    for misspelt in {name[:-1] for name in names} | {name + "x" for name in names}:
        meant = registry.closest_adapter_name(misspelt)
        assert meant in (None, "auto") or registry.adapter_name_for_provider(meant, "") is not None, misspelt
        assert meant != "mock", misspelt


@pytest.mark.usefixtures("fresh_registry")
@pytest.mark.parametrize("provides", [("company-agent", None), None, 5, property(lambda self: ("company-agent",))])
def test_a_plugin_with_unusable_aliases_does_not_break_the_hint(provides: object) -> None:
    registry.register_adapter("in-house", type("_InHouseAdapter", (ClaudeCodeAdapter,), {"provides": provides}))
    assert registry.closest_adapter_name("clude") == "claude"
    assert registry.closest_adapter_name("openai") is None


@pytest.mark.usefixtures("fresh_registry")
@pytest.mark.parametrize("computed", [property, cached_property])
def test_a_refusal_does_not_compute_the_aliases_of_an_adapter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], computed: Callable[..., Any]
) -> None:
    aliases: list[str] = []

    def provides(_: object) -> tuple[str, ...]:
        if not aliases:
            raise FileNotFoundError("aliases.txt")
        return tuple(aliases)

    adapter = type("_InHouseAdapter", (ClaudeCodeAdapter,), {"provides": computed(provides)})()
    registry.register_adapter("in-house", adapter)
    monkeypatch.setattr(preflight.shutil, "which", lambda name, **_: None)
    for configured in ([], ["claude-old"]):
        aliases[:] = configured
        with pytest.raises(SystemExit):
            preflight.ensure_cli_adapter_available("clude")
        captured = capsys.readouterr()
        assert "Did you mean 'claude'?" in captured.out + captured.err
    aliases[:] = ["claude-new"]
    assert registry.closest_adapter_name("claude-new") == "claude"
    assert registry.adapter_name_for_provider("claude-new", "") == "in-house"
    # The lookup has computed the aliases, so it is known now that this is one.
    assert registry.closest_adapter_name("claude-new") is None


@pytest.mark.usefixtures("fresh_registry")
def test_an_option_suggests_only_the_adapters_it_accepts() -> None:
    """An option keeps the names it was built with; an adapter can be registered later."""

    def refusal(option: click.Choice[str], value: str) -> str:
        result = CliRunner().invoke(
            click.Command("probe", params=[click.Option(["--cli"], type=option)]), ["--cli", value]
        )
        assert result.exit_code == 2
        return result.output

    earlier = adapter_cli_choice()
    registry.register_adapter("company-agent", ClaudeCodeAdapter)
    registry.register_adapter("clude", ClaudeCodeAdapter)
    assert "Did you mean" not in refusal(earlier, "company-agnt")
    assert "Did you mean 'claude'?" in refusal(earlier, "cludee")
    assert "Did you mean 'company-agent'?" in refusal(adapter_cli_choice(), "company-agnt")
    assert "Did you mean 'clude'?" in refusal(adapter_cli_choice(), "cludee")


@pytest.mark.usefixtures("fresh_registry")
@pytest.mark.parametrize("cli", ["codex", "clude"])
def test_a_refusal_only_reads_the_registry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cli: str
) -> None:
    """It can come while another thread loads the plugins, and must not affect later lookups."""

    class _InHouseAdapter(ClaudeCodeAdapter):
        """Has the aliases of its parent, so a lookup by alias raises an error."""

    registry.register_adapter("in-house", _InHouseAdapter)
    monkeypatch.setattr(registry, "entry_points", MagicMock(side_effect=OSError("damaged metadata")))
    monkeypatch.setattr(registry, "_entrypoints_loaded", False)
    monkeypatch.setattr(preflight.shutil, "which", lambda name, **_: None)
    adapters = dict(registry._ADAPTERS)
    with pytest.raises(SystemExit):
        preflight.ensure_cli_adapter_available(cli)
    captured = capsys.readouterr()
    output = " ".join((captured.out + captured.err).split())
    assert f"'{cli}' not found in PATH" in output
    assert ("Did you mean 'claude'?" in output) is (cli == "clude")
    assert adapters == registry._ADAPTERS
    assert not registry._PROVIDER_ALIAS_TABLE
    assert not registry._provider_aliases_built
    assert not registry._entrypoints_loaded
