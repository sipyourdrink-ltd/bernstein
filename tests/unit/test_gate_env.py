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
    "CI",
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
    "COMMONPROGRAMFILES",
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


@pytest.mark.parametrize("name", [*_KEPT, *_WINDOWS])
def test_tool_variables_survive(name: str) -> None:
    from bernstein.core.quality.gate_env import build_gate_env

    assert build_gate_env(base_env={"PATH": "/bin", "HOME": "/home/me", name: "kept"}) == {
        "PATH": "/bin",
        "HOME": "/home/me",
        name: "kept",
    }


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
    assert _parse(tmp_path, "[DATABASE_URL, 'ProgramFiles(Arm)']").env_passthrough == [
        "DATABASE_URL",
        "ProgramFiles(Arm)",
    ]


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
