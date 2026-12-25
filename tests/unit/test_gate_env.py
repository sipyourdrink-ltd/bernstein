"""Quality-gate commands run with a filtered environment.

The runner tests start real child processes that write down the environment they
received. Every value is a canary made up here; no test reads a real credential.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from bernstein.core.models import Complexity, Scope, Task

from bernstein.core.quality.gate_runner import GatePipelineStep, GateRunner
from bernstein.core.quality.quality_gates import QualityGatesConfig, _run_command

_CANARY = "canary-value"

#: Never delivered, even when an operator lists them.
_BLOCKED = (
    "BERNSTEIN_AUTH_TOKEN",
    "BERNSTEIN_AGENT_TOKEN",
    "BERNSTEIN_HOOK_SECRET",
    "CF_ACCESS_CLIENT_ID",
    "CF_ACCESS_CLIENT_SECRET",
)

#: Withheld unless an operator lists them.
_WITHHELD = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "SSH_AUTH_SOCK")

#: One or more names from every group a gate needs to keep working.
_KEPT = (
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "UV_CACHE_DIR",
    "UV_PROJECT_ENVIRONMENT",
    "PIP_CACHE_DIR",
    "npm_config_cache",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "GOPATH",
    "GOMODCACHE",
    "GOCACHE",
    "JAVA_HOME",
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "NODE_USE_SYSTEM_CA",
    "UV_SYSTEM_CERTS",
    "UV_NATIVE_TLS",
    "CI",
    "GITHUB_ACTIONS",
    "LD_LIBRARY_PATH",
)

#: Without these a command could do more than the operator allowed.
_RESTRICTIONS = (
    "UV_OFFLINE",
    "UV_PYTHON_DOWNLOADS",
    "PIP_NO_INDEX",
    "npm_config_offline",
    "NPM_CONFIG_OFFLINE",
    "CARGO_NET_OFFLINE",
    "GOTOOLCHAIN",
    "GIT_TERMINAL_PROMPT",
    "GIT_ALLOW_PROTOCOL",
    "BERNSTEIN_NETWORK_POLICY",
)

#: Say where packages come from. Withheld, because the URL or file can hold a token.
_PACKAGE_SOURCES = (
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "PIP_FIND_LINKS",
    "PIP_CONFIG_FILE",
    "UV_INDEX_URL",
    "UV_DEFAULT_INDEX",
    "UV_INDEX",
    "UV_EXTRA_INDEX_URL",
    "UV_FIND_LINKS",
    "UV_CONFIG_FILE",
    "UV_PYTHON_INSTALL_MIRROR",
    "npm_config_registry",
    "NPM_CONFIG_REGISTRY",
    "NPM_CONFIG_USERCONFIG",
    "npm_config_@acme-corp:registry",
    "PNPM_CONFIG_REGISTRY",
    "COREPACK_NPM_REGISTRY",
    "YARN_NPM_REGISTRY_SERVER",
    "CARGO_REGISTRIES_ACME_INDEX",
    "GOPROXY",
    "GOPRIVATE",
    "GOSUMDB",
    "RUSTUP_DIST_SERVER",
)

#: As ``os.environ`` spells them on Windows, where Python upper-cases every name.
_WINDOWS = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "ALLUSERSPROFILE",
    "COMMONPROGRAMFILES",
    "OS",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "NPM_CONFIG_CACHE",
)

_DUMP_ENV = """\
import json, os, pathlib, sys

pathlib.Path(sys.argv[1]).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
pathlib.Path("coverage.json").write_text(json.dumps({"totals": {"percent_covered": 90}}), encoding="utf-8")
pathlib.Path(".benchmark_results.json").write_text(
    json.dumps({"benchmarks": [{"name": "b", "stats": {"mean": 1.0}}]}), encoding="utf-8"
)
"""


class _EnvProbe:
    """A command that writes the environment it was started with to a file."""

    def __init__(self, root: Path) -> None:
        self.script = root / "dump_env.py"
        self.script.write_text(_DUMP_ENV, encoding="utf-8")
        self.out = root / "child-env.json"
        self.argv = (Path(sys.executable).as_posix(), self.script.as_posix(), self.out.as_posix())
        self.command = " ".join(f'"{part}"' for part in self.argv)

    def seen(self) -> dict[str, str]:
        """Return what the child saw. Fails if no child ran."""
        return json.loads(self.out.read_text(encoding="utf-8"))


@pytest.fixture
def probe(tmp_path: Path) -> _EnvProbe:
    return _EnvProbe(tmp_path)


@pytest.fixture(autouse=True)
def _canaries(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _PACKAGE_SOURCES:
        monkeypatch.delenv(name, raising=False)
    for name in (*_BLOCKED, *_WITHHELD):
        monkeypatch.setenv(name, _CANARY)


def _assert_filtered(env: dict[str, str]) -> None:
    leaked = sorted(set(env) & {*_BLOCKED, *_WITHHELD})
    assert leaked == []
    assert _CANARY not in env.values()
    assert env["PATH"]


def _task() -> Task:
    return Task(
        id="T-gate-env",
        title="Gate environment",
        description="Run a gate command.",
        role="backend",
        scope=Scope.SMALL,
        complexity=Complexity.LOW,
        owned_files=["module.py"],
    )


def _config(probe: _EnvProbe, passthrough: list[str], *, gates: int = 1, cache: bool = False) -> QualityGatesConfig:
    names = ("security_scan", "dep_audit", "lint")[:gates]
    return QualityGatesConfig(
        pipeline=[
            GatePipelineStep(name=name, required=True, condition="always", command_override=probe.command)
            for name in names
        ],
        cache_enabled=cache,
        env_passthrough=passthrough,
    )


# ---------------------------------------------------------------------------
# Every runner, with a real child process
# ---------------------------------------------------------------------------


def test_shell_command_child_gets_no_secrets(probe: _EnvProbe, tmp_path: Path) -> None:
    ok, detail, _code = _run_command(probe.command, tmp_path, 60)

    assert ok, detail
    _assert_filtered(probe.seen())


def test_benchmark_child_gets_no_secrets(probe: _EnvProbe, tmp_path: Path) -> None:
    from bernstein.core.quality.benchmark_gate import BenchmarkGate

    BenchmarkGate(tmp_path, tmp_path, benchmark_command=probe.command).measure_current()

    _assert_filtered(probe.seen())


def test_coverage_child_gets_no_secrets(probe: _EnvProbe, tmp_path: Path) -> None:
    from bernstein.core.quality.coverage_gate import CoverageGate

    CoverageGate(tmp_path, tmp_path, coverage_command=probe.command).measure_current()

    _assert_filtered(probe.seen())


def test_formatter_child_gets_no_secrets(probe: _EnvProbe, tmp_path: Path) -> None:
    from bernstein.core.quality.auto_formatter import FormatterConfig, auto_format_changed_files

    registry = [FormatterConfig(language="Any", command=probe.argv, extensions=frozenset({".txt"}))]
    results = auto_format_changed_files(tmp_path, ["a.txt"], registry=registry)

    assert [result.error for result in results] == [None]
    _assert_filtered(probe.seen())


def test_behavior_probe_child_gets_no_secrets(probe: _EnvProbe, tmp_path: Path) -> None:
    from bernstein.core.quality.behavior_probe import BehaviorProbeConfig, probe_changed_surface

    (tmp_path / "module.py").write_text(
        "import json, os, pathlib\n"
        f"pathlib.Path({probe.out.as_posix()!r}).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
        "def same(value: int) -> int:\n"
        "    return value\n",
        encoding="utf-8",
    )
    config = BehaviorProbeConfig(enabled=True, max_probes_per_callable=1)
    asyncio.run(probe_changed_surface(tmp_path, ["module.py"], config))

    env = probe.seen()
    _assert_filtered(env)
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


@pytest.mark.skipif(sys.platform == "win32", reason="stands in for uv with a shebang script")
@pytest.mark.parametrize("inside_running_loop", [False, True])
def test_generated_integration_test_child_gets_no_secrets(
    probe: _EnvProbe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside_running_loop: bool
) -> None:
    from bernstein.core.quality import integration_test_gen as gen

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(f"#!/bin/sh\nexec {probe.command}\n", encoding="utf-8")
    fake_uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    (tmp_path / "tests" / "integration").mkdir(parents=True)

    async def _from_running_loop() -> gen.IntegTestGenResult:
        return gen.run_integration_test_gen_sync(_task(), tmp_path, gen.IntegTestGenConfig(enabled=True))

    async def _directly() -> gen.IntegTestGenResult:
        return await gen.generate_and_run(_task(), tmp_path, gen.IntegTestGenConfig(enabled=True))

    with (
        patch.object(gen, "_get_diff", return_value="+x = 1\n"),
        patch("bernstein.core.llm.call_llm", new=AsyncMock(return_value="def test_x():\n    pass\n")),
    ):
        result = asyncio.run(_from_running_loop() if inside_running_loop else _directly())

    assert result.passed, result.detail
    _assert_filtered(probe.seen())


# ---------------------------------------------------------------------------
# Passthrough, from the configuration to the child
# ---------------------------------------------------------------------------


def test_passthrough_reaches_the_gate_child_but_not_the_next_run(probe: _EnvProbe, tmp_path: Path) -> None:
    listed = ["DATABASE_URL", "SSH_AUTH_SOCK", *_BLOCKED]
    asyncio.run(GateRunner(_config(probe, listed), tmp_path).run_all(_task(), tmp_path))
    first = probe.seen()

    asyncio.run(GateRunner(_config(probe, []), tmp_path).run_all(_task(), tmp_path))
    second = probe.seen()

    assert first["DATABASE_URL"] == _CANARY
    assert first["SSH_AUTH_SOCK"] == _CANARY
    assert "ANTHROPIC_API_KEY" not in first
    assert sorted(set(first) & set(_BLOCKED)) == []
    _assert_filtered(second)


def test_passthrough_reaches_a_thread_the_generated_test_gate_starts() -> None:
    from bernstein.core.quality import integration_test_gen as gen
    from bernstein.core.quality.gate_env import GateEnvironment, current_gate_env, gate_env_scope

    async def _record(*_args: object) -> dict[str, str]:
        return current_gate_env()

    async def _from_running_loop() -> object:
        return gen.run_integration_test_gen_sync(_task(), Path(), gen.IntegTestGenConfig(enabled=True))

    with (
        patch.object(gen, "generate_and_run", new=_record),
        gate_env_scope(GateEnvironment(["DATABASE_URL"])),
    ):
        env = asyncio.run(_from_running_loop())

    assert isinstance(env, dict)
    assert env["DATABASE_URL"] == _CANARY


# ---------------------------------------------------------------------------
# The policy itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [*_KEPT, *_RESTRICTIONS, *_WINDOWS])
def test_tool_variables_survive(name: str) -> None:
    from bernstein.core.quality.gate_env import build_gate_env

    assert build_gate_env(base_env={"PATH": "/bin", "HOME": "/home/me", name: "kept"}) == {
        "PATH": "/bin",
        "HOME": "/home/me",
        name: "kept",
    }


@pytest.mark.parametrize("name", _PACKAGE_SOURCES)
def test_package_sources_need_the_passthrough(name: str) -> None:
    from bernstein.core.quality.gate_env import build_gate_env

    base = {"PATH": "/bin", name: _CANARY}

    assert build_gate_env(base_env=base) == {"PATH": "/bin"}
    assert build_gate_env([name], base_env=base) == base


def test_no_hook_secret_is_derived_from_the_operator_token() -> None:
    from bernstein.core.quality.gate_env import build_gate_env

    base = {"PATH": "/bin", "BERNSTEIN_AUTH_TOKEN": _CANARY}

    assert build_gate_env(["BERNSTEIN_HOOK_SECRET"], base_env=base) == {"PATH": "/bin"}


@pytest.mark.parametrize("name", [*_BLOCKED, "CF_ACCESS_ANYTHING", "bernstein_auth_token"])
def test_blocked_names_cannot_be_passed_through(name: str) -> None:
    from bernstein.core.quality.gate_env import build_gate_env

    assert build_gate_env([name], base_env={"PATH": "/bin", name: _CANARY}) == {"PATH": "/bin"}


# ---------------------------------------------------------------------------
# What the operator sees
# ---------------------------------------------------------------------------


def test_withheld_names_are_logged_once_per_run_without_values(
    probe: _EnvProbe, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config(probe, ["DATABASE_URL", "BERNSTEIN_AUTH_TOKEN"], gates=2)
    with caplog.at_level(logging.INFO, logger="bernstein.core.quality.gate_env"):
        asyncio.run(GateRunner(config, tmp_path).run_all(_task(), tmp_path))

    records = [record for record in caplog.records if record.name == "bernstein.core.quality.gate_env"]
    withheld = [record.getMessage() for record in records if record.levelno == logging.INFO]
    ignored = [record.getMessage() for record in records if record.levelno == logging.WARNING]
    assert len(withheld) == 1
    assert "ANTHROPIC_API_KEY" in withheld[0]
    assert "DATABASE_URL" not in withheld[0]
    assert "quality_gates.env_passthrough" in withheld[0]
    assert len(ignored) == 1
    assert "BERNSTEIN_AUTH_TOKEN" in ignored[0]
    assert _CANARY not in caplog.text


def test_withheld_package_sources_are_warned_about_once_per_run(
    probe: _EnvProbe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name in _PACKAGE_SOURCES:
        monkeypatch.setenv(name, f"https://user:{_CANARY}@packages.example.test/simple")
    listed = "UV_INDEX_URL"
    with caplog.at_level(logging.INFO, logger="bernstein.core.quality.gate_env"):
        asyncio.run(GateRunner(_config(probe, [listed], gates=2), tmp_path).run_all(_task(), tmp_path))

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "quality_gates.env_passthrough" in warnings[0]
    named = set(warnings[0].replace(",", " ").replace(".", " ").split())
    # Windows folds the two spellings of an npm name into one variable.
    assert {name.upper() for name in _PACKAGE_SOURCES if name != listed} <= {name.upper() for name in named}
    assert listed not in named
    assert _CANARY not in caplog.text
    assert set(probe.seen()) & set(_PACKAGE_SOURCES) == {listed}


def test_no_warning_without_a_withheld_package_source(
    probe: _EnvProbe, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="bernstein.core.quality.gate_env"):
        asyncio.run(GateRunner(_config(probe, []), tmp_path).run_all(_task(), tmp_path))

    assert [record.levelname for record in caplog.records] == ["INFO"]


def _gate_details(root: Path, script: str, *, name: str = "security_scan", changed: tuple[str, ...] = ()) -> str:
    (root / "gate.py").write_text(script, encoding="utf-8")
    command = f'"{Path(sys.executable).as_posix()}" "{(root / "gate.py").as_posix()}"'
    step = GatePipelineStep(name=name, required=True, condition="always", command_override=command)
    runner = GateRunner(QualityGatesConfig(large_file_threshold=1), root)
    return asyncio.run(runner.run_gate(step, _task(), root, list(changed))).details


def test_failed_gate_names_what_was_withheld(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for number in range(40):
        monkeypatch.setenv(f"AAA_UNRELATED_{number:02}", _CANARY)
    monkeypatch.setenv("GOPROXY", _CANARY)
    monkeypatch.setenv("ZZZ_SERVICE_URL", _CANARY)

    details = _gate_details(tmp_path, "import os\nos.environ['ZZZ_SERVICE_URL']\n")

    *output, hint = details.splitlines()
    assert "KeyError: 'ZZZ_SERVICE_URL'" in output
    # The variable the output mentions comes first, then the package source.
    assert hint.index("ZZZ_SERVICE_URL") < hint.index("GOPROXY") < hint.index("AAA_UNRELATED_00")
    assert "AAA_UNRELATED_39" not in hint
    assert " more" in hint
    assert "quality_gates.env_passthrough" in hint
    assert len(hint) < 400
    assert not any(name in hint for name in _BLOCKED)
    assert _CANARY not in details


def test_a_very_long_variable_name_does_not_flood_the_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("A" * 5000, _CANARY)

    assert len(_gate_details(tmp_path, "raise SystemExit(1)\n")) < 600


def test_no_hint_when_the_gate_passes_or_starts_no_command(tmp_path: Path) -> None:
    assert "env_passthrough" not in _gate_details(tmp_path, "print('fine')\n")

    (tmp_path / "big.txt").write_text("a\nb\nc\n", encoding="utf-8")
    details = _gate_details(tmp_path, "", name="large_file", changed=("big.txt",))
    assert "big.txt" in details
    assert "env_passthrough" not in details


def test_evasion_benchmark_output_does_not_depend_on_the_host_environment(tmp_path: Path) -> None:
    from bernstein.eval.bench.gate_evasion_suite import _scrub

    details = _gate_details(tmp_path, "print('finding')\nraise SystemExit(1)\n")

    assert "env_passthrough" in details
    assert _scrub(details, tmp_path).strip() == "finding"


# ---------------------------------------------------------------------------
# Gate result cache
# ---------------------------------------------------------------------------


def _cache_key(root: Path, passthrough: list[str]) -> str | None:
    step = GatePipelineStep(name="tests", required=True, condition="always")
    runner = GateRunner(QualityGatesConfig(env_passthrough=passthrough), root)
    return runner._make_cache_key_sync(step, root, [])


def test_cache_key_follows_the_passthrough_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    none, one = _cache_key(tmp_path, []), _cache_key(tmp_path, ["DATABASE_URL"])
    assert none is not None
    assert none != one
    assert _cache_key(tmp_path, ["DATABASE_URL", "OTHER"]) == _cache_key(tmp_path, ["OTHER", "DATABASE_URL"])

    # The value stays out of the key; whether the variable is set at all does not.
    monkeypatch.setenv("DATABASE_URL", "another-canary")
    assert _cache_key(tmp_path, ["DATABASE_URL"]) == one
    monkeypatch.delenv("DATABASE_URL")
    assert _cache_key(tmp_path, ["DATABASE_URL"]) != one


def test_cache_key_carries_the_policy_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bernstein.core.quality import gate_env

    before = _cache_key(tmp_path, [])
    monkeypatch.setattr(gate_env, "GATE_ENV_POLICY_VERSION", gate_env.GATE_ENV_POLICY_VERSION + 1)

    assert _cache_key(tmp_path, []) != before


def test_result_cached_before_a_passthrough_change_is_not_reused(probe: _EnvProbe, tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "module.py").write_text("x = 1\n", encoding="utf-8")
    step = _config(probe, []).pipeline
    assert step is not None

    def _run(passthrough: list[str]) -> bool:
        runner = GateRunner(_config(probe, passthrough, cache=True), tmp_path)
        return asyncio.run(runner.run_gate(step[0], _task(), tmp_path, ["module.py"])).cached

    assert [_run([]), _run([]), _run(["DATABASE_URL"])] == [False, True, False]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _parse(tmp_path: Path, value: str) -> QualityGatesConfig:
    from bernstein.core.seed import parse_seed

    seed = tmp_path / "bernstein.yaml"
    seed.write_text(f"goal: test\nquality_gates:\n  env_passthrough: {value}\n", encoding="utf-8")
    gates = parse_seed(seed).quality_gates
    assert gates is not None
    return gates


def test_seed_parser_reads_env_passthrough(tmp_path: Path) -> None:
    # Each of these is a name the log can tell the operator to list.
    names = ["DATABASE_URL", "ProgramFiles(Arm)", *_PACKAGE_SOURCES]

    assert _parse(tmp_path, json.dumps(names)).env_passthrough == names


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("DATABASE_URL", "must be a list"),
        ("{DATABASE_URL: x}", "must be a list"),
        ("[1]", "must contain only strings"),
        ("['DATABASE_URL=canary-value']", "variable name"),
        ("['AWS_*']", "variable name"),
        ("['']", "variable name"),
    ],
)
def test_seed_parser_rejects_anything_but_names(tmp_path: Path, value: str, message: str) -> None:
    from bernstein.core.seed import SeedError

    with pytest.raises(SeedError, match=rf"quality_gates\.env_passthrough.*{message}") as excinfo:
        _parse(tmp_path, value)

    assert _CANARY not in str(excinfo.value)


def test_schema_knows_env_passthrough() -> None:
    from pydantic import ValidationError

    from bernstein.core.config.config_schema import QualityGatesSchema

    assert QualityGatesSchema().env_passthrough == []
    assert QualityGatesSchema(env_passthrough=["DATABASE_URL"]).env_passthrough == ["DATABASE_URL"]
    with pytest.raises(ValidationError, match="env_passthrough"):
        QualityGatesSchema.model_validate({"env_passthrough": "DATABASE_URL"})
