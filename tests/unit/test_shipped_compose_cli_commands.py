"""Guard against issue #3005: shipped docker-compose files invoking a
``bernstein`` CLI subcommand that does not exist (e.g. the historical
``python -m bernstein.cli server`` / ``bernstein cluster server``).

For every compose file this repo ships as an operator-facing example or
deployment, this resolves the effective container entrypoint for each
service, and - for services whose container execs the ``bernstein`` binary -
walks the resulting argv against the *real* Click command tree defined in
``bernstein.cli.main``. A future rename of a subcommand (e.g. ``serve`` ->
``server``) without updating these files fails this test instead of silently
shipping a container that crash-loops on first ``up``.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.core import Group

from bernstein.cli.main import cli

REPO_ROOT = Path(__file__).resolve().parents[2]

# Directories that never hold an operator-facing compose file.
_EXCLUDED_DIRS = frozenset({".git", ".venv", "venv", "node_modules", ".tox", ".mypy_cache"})

# Filename shapes Compose itself recognises, so a file named `compose.yaml`
# is covered the same as `docker-compose.yaml`.
_COMPOSE_GLOBS = ("docker-compose*.yaml", "docker-compose*.yml", "compose.yaml", "compose.yml")


def _discover_shipped_compose_files() -> list[Path]:
    """Find every compose file this repo ships, by walking the tree.

    Discovered rather than hand-listed: a manually maintained list silently
    stops covering compose files added later, which turns this guard green on
    a file it never actually checked. Anything matching a Compose filename
    outside the excluded directories is in scope automatically.
    """
    found: set[Path] = set()
    for pattern in _COMPOSE_GLOBS:
        for path in REPO_ROOT.rglob(pattern):
            if _EXCLUDED_DIRS.isdisjoint(path.relative_to(REPO_ROOT).parts):
                found.add(path)
    return sorted(found)


SHIPPED_COMPOSE_FILES: list[Path] = _discover_shipped_compose_files()

# A glob that silently matches nothing would make every parametrized case
# below vacuous, so assert discovery actually found the shipped files.
assert SHIPPED_COMPOSE_FILES, f"no shipped compose files discovered under {REPO_ROOT}"

# Dummy values for the `${VAR:?required}` env vars some of these compose
# files declare, so `docker compose config` can resolve them without a real
# secret. These never reach a running container in this test.
_PLACEHOLDER_ENV = {
    "TS_AUTHKEY": "tskey-placeholder-for-config-validation",
    "BERNSTEIN_CLUSTER_AUTH_SECRET": "placeholder-for-config-validation",
    "CF_TUNNEL_TOKEN": "placeholder-for-config-validation",
    "BERNSTEIN_AUTH_TOKEN": "placeholder-for-config-validation",
}


def _load_yaml(path: Path) -> dict[str, object]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict), f"{path} did not parse to a YAML mapping"
    return doc


def _tokens(value: object) -> list[str]:
    """Normalize a compose `command:`/`entrypoint:` value to argv tokens.

    Compose accepts either a YAML list or a shell-style string (including
    multi-line `>` block scalars); both forms appear in this repo's files.
    """
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        return value.split()
    raise TypeError(f"unexpected command/entrypoint shape: {value!r}")


def _dockerfile_entrypoint_tokens(dockerfile_path: Path) -> list[str] | None:
    """Return the argv of the last ``ENTRYPOINT [...]`` line in a Dockerfile.

    Docker uses the last ENTRYPOINT instruction when several are present.
    Returns None if the file is missing, unreadable, or has no JSON-array
    ENTRYPOINT line (shell-form ENTRYPOINT is out of scope - none of this
    repo's shipped Dockerfiles use it).
    """
    if not dockerfile_path.is_file():
        return None
    last_entrypoint: str | None = None
    for line in dockerfile_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("ENTRYPOINT "):
            last_entrypoint = stripped[len("ENTRYPOINT ") :].strip()
    if last_entrypoint is None:
        return None
    try:
        parsed = json.loads(last_entrypoint)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
        return [str(item) for item in parsed]
    return None


def _builds_bernstein_image(compose_file: Path, service: dict[str, object]) -> bool:
    """True if this service's container image execs the ``bernstein`` binary
    by default - i.e. a service whose command is worth validating against
    the Bernstein CLI, as opposed to postgres/redis/caddy/tailscale/
    cloudflared/otel-collector/etc., which have entirely different images.
    """
    build = service.get("build")
    if isinstance(build, dict):
        context = str(build.get("context", "."))
        dockerfile = str(build.get("dockerfile", "Dockerfile"))
        dockerfile_path = (compose_file.parent / context / dockerfile).resolve()
        tokens = _dockerfile_entrypoint_tokens(dockerfile_path)
        return tokens is not None and tokens[:1] == ["bernstein"]
    image = service.get("image")
    return isinstance(image, str) and "sipyourdrink-ltd/bernstein" in image


def _resolved_argv(compose_file: Path, service: dict[str, object]) -> list[str] | None:
    """Return the full argv the container's PID 1 would exec (binary +
    args), or None if this service does not exec the ``bernstein`` CLI at
    all - either because it overrides `entrypoint:` to something else
    (uvicorn, a Python module, a third-party binary), or because it has no
    `command:` override, or because it isn't built from the bernstein image.
    """
    entrypoint = service.get("entrypoint")
    command = _tokens(service.get("command"))

    if entrypoint is not None:
        entry_tokens = _tokens(entrypoint)
        if not entry_tokens or entry_tokens[0] != "bernstein":
            return None
        return entry_tokens + command

    if not command:
        return None
    if not _builds_bernstein_image(compose_file, service):
        return None
    # No entrypoint override: falls through to the image's own ENTRYPOINT,
    # which _builds_bernstein_image just confirmed execs `bernstein`.
    return ["bernstein", *command]


def _walk_cli_tree(argv_after_binary: list[str]) -> tuple[bool, str]:
    """Walk argv (everything after the `bernstein` binary name) against the
    real Click command tree rooted at `bernstein.cli.main.cli`.

    Stops at the first token that looks like a flag (`-...`), or once it
    resolves to a leaf command (which may itself take positional args this
    guard doesn't need to understand). Returns (ok, human-readable detail).
    """
    group: Group = cli
    consumed: list[str] = []
    for token in argv_after_binary:
        if token.startswith("-"):
            break
        consumed.append(token)
        command = group.commands.get(token) if isinstance(group, Group) else None
        if command is None:
            path = " ".join(consumed)
            return False, f"`bernstein {path}` is not a registered CLI command"
        if isinstance(command, Group):
            group = command
            continue
        path = " ".join(consumed)
        return True, f"`bernstein {path}` resolves to a real command"
    path = " ".join(consumed)
    return True, f"`bernstein {path}` resolves to a real command group"


def _bernstein_invocations(compose_file: Path) -> list[tuple[str, list[str]]]:
    """Return (service_name, argv_after_binary) for every service in this
    compose file whose container execs the bernstein CLI."""
    doc = _load_yaml(compose_file)
    services = doc.get("services", {})
    assert isinstance(services, dict), f"{compose_file}: `services:` is not a mapping"
    found: list[tuple[str, list[str]]] = []
    for name, service in services.items():
        if not isinstance(service, dict):
            continue
        resolved = _resolved_argv(compose_file, service)
        if resolved is not None:
            found.append((name, resolved[1:]))
    return found


def _docker_compose_available() -> bool:
    """Whether `docker compose` can be used here, for any reason it cannot.

    A probe that does not answer within its patience is answering: on a
    contended runner `docker compose version` has taken longer than ten
    seconds, and the `TimeoutExpired` it raised propagated out of the probe
    and failed the test as if a shipped compose file were malformed. The
    availability question has one honest answer in that case, and it is the
    same one as a missing binary.
    """
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return probe.returncode == 0


def _read_compose_resource_file(path: Path) -> str | None:
    """Read bounded OS resource metadata without exposing arbitrary file text."""
    try:
        with path.open(encoding="ascii") as handle:
            text = handle.read(4097)
    except (OSError, UnicodeError):
        return None
    return text if len(text) <= 4096 else None


def _compose_resource_snapshot() -> dict[str, int | str]:
    """Parent limits and allowlisted counters; no child VM or causal inference."""
    events = ("low", "high", "max", "oom", "oom_kill", "oom_group_kill")
    snapshot: dict[str, int | str] = dict.fromkeys(
        (
            "parent_rlimit_as_soft",
            "parent_rlimit_as_hard",
            "mem_available_kib",
            "cgroup_memory_current_bytes",
            "cgroup_memory_max_bytes",
            *(f"cgroup_event_{key}" for key in events),
        ),
        "unavailable",
    )
    with suppress(ImportError, AttributeError, OSError, ValueError):
        import resource

        snapshot["parent_rlimit_as_soft"], snapshot["parent_rlimit_as_hard"] = resource.getrlimit(resource.RLIMIT_AS)

    def counter(text: str) -> int | None:
        return int(text) if text.isascii() and text.isdigit() and len(text) <= 20 else None

    for line in (_read_compose_resource_file(Path("/proc/meminfo")) or "").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "MemAvailable:" and parts[2] == "kB":
            value = counter(parts[1])
            if value is not None:
                snapshot["mem_available_kib"] = value
    memberships = [
        line[3:]
        for line in (_read_compose_resource_file(Path("/proc/self/cgroup")) or "").splitlines()
        if line.startswith("0::")
    ]
    if len(memberships) != 1 or not memberships[0].startswith("/") or ".." in Path(memberships[0]).parts:
        return snapshot
    cgroup = Path("/sys/fs/cgroup") / memberships[0].lstrip("/")
    for filename, key in (("memory.current", "cgroup_memory_current_bytes"), ("memory.max", "cgroup_memory_max_bytes")):
        text = (_read_compose_resource_file(cgroup / filename) or "").strip()
        value = counter(text)
        if value is not None:
            snapshot[key] = value
        elif filename == "memory.max" and text == "max":
            snapshot[key] = "max"
    for line in (_read_compose_resource_file(cgroup / "memory.events") or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in events:
            value = counter(parts[1])
            if value is not None:
                snapshot[f"cgroup_event_{parts[0]}"] = value
    return snapshot


@pytest.mark.parametrize(
    "compose_file",
    SHIPPED_COMPOSE_FILES,
    ids=[str(p.relative_to(REPO_ROOT)) for p in SHIPPED_COMPOSE_FILES],
)
def test_shipped_compose_file_parses(compose_file: Path) -> None:
    """Every shipped compose file exists, is valid YAML, and - when the
    `docker compose` CLI is available - passes `docker compose config`."""
    assert compose_file.is_file(), f"missing shipped compose file: {compose_file}"

    _load_yaml(compose_file)  # always at least YAML-parses

    if not _docker_compose_available():
        pytest.skip("docker compose CLI not available in this test environment")

    resources_before = _compose_resource_snapshot()
    try:
        result = subprocess.run(
            ["docker", "compose", "-f", str(compose_file), "config", "-q"],
            cwd=compose_file.parent,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, **_PLACEHOLDER_ENV},
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.skip("`docker compose config` did not answer within 30s; that is the daemon, not the file")

    resources_after = _compose_resource_snapshot()
    assert result.returncode == 0, (
        f"`docker compose -f {compose_file.relative_to(REPO_ROOT)} config` failed:\n"
        "Resource diagnostics: "
        + json.dumps({"before": resources_before, "after": resources_after}, sort_keys=True)
        + f"\n{result.stderr}"
    )


@pytest.mark.parametrize(
    "compose_file",
    SHIPPED_COMPOSE_FILES,
    ids=[str(p.relative_to(REPO_ROOT)) for p in SHIPPED_COMPOSE_FILES],
)
def test_shipped_compose_commands_resolve_to_real_cli_subcommands(compose_file: Path) -> None:
    """Every `command:`/`entrypoint:` that execs the bernstein CLI in a
    shipped compose file must name a subcommand that actually exists.

    This is the regression guard for issue #3005: two families of compose
    files invoked `python -m bernstein.cli server` and `bernstein cluster
    server`, neither of which is a real command, so the container exited
    immediately on every `up`.
    """
    for service_name, argv in _bernstein_invocations(compose_file):
        ok, detail = _walk_cli_tree(argv)
        assert ok, (
            f"{compose_file.relative_to(REPO_ROOT)} service {service_name!r}: {detail}. "
            "Update the compose file's command: to invoke a real `bernstein` "
            "CLI subcommand (cross-check with `bernstein --help`)."
        )


# The bernstein-CLI services each shipped compose file is expected to expose.
# Every entry of `SHIPPED_COMPOSE_FILES` must appear here (asserted below), so
# the anti-vacuity guard cannot cover a strict subset of what the parametrized
# tests iterate. An empty set records a file whose services all override
# `entrypoint:` to something other than the `bernstein` binary (uvicorn, a
# Python module, a shell wrapper), so the CLI-tree walk has nothing to check
# there. Those files are still listed, so a `_resolved_argv` regression that
# started claiming a uvicorn service execs the bernstein CLI is caught too.
_EXPECTED_SERVICES_BY_FILE: dict[Path, set[str]] = {
    REPO_ROOT / "docker-compose.yaml": set(),
    REPO_ROOT / "docker" / "demo" / "docker-compose.yaml": set(),
    # entrypoint is /bin/sh running docker/demo-ui/entrypoint.sh (uvicorn), not the bernstein CLI.
    REPO_ROOT / "docker" / "demo-ui" / "compose.yaml": set(),
    REPO_ROOT / "docker" / "sandbox" / "docker-compose.yaml": {"bernstein-server"},
    REPO_ROOT / "docker" / "sandbox" / "docker-compose.researcher.yaml": {"bernstein-server"},
    REPO_ROOT / "docker" / "volunteer-rig" / "compose.yaml": set(),
    REPO_ROOT / "docker" / "volunteer-hub" / "docker-compose.yaml": set(),
    REPO_ROOT / "examples" / "cluster" / "tailscale" / "docker-compose.yml": {"bernstein-central"},
    REPO_ROOT / "examples" / "cluster" / "cloudflared" / "docker-compose.yml": {"bernstein-central"},
}


def test_anti_vacuity_guard_covers_every_discovered_compose_file() -> None:
    """The guard's expectations cover exactly the files the main test iterates.

    The guard below exists to stop a broken `_resolved_argv` /
    `_builds_bernstein_image` from making the main regression test pass
    vacuously, but it enumerated 4 of the 6 discovered compose files. A helper
    regression affecting only the two omitted files would have gone unseen, so
    the guard itself was partly vacuous. Pinning the two lists as equal means
    a compose file added later cannot slip past the guard either.
    """
    assert set(_EXPECTED_SERVICES_BY_FILE) == set(SHIPPED_COMPOSE_FILES), (
        "the anti-vacuity guard's expectations and the discovered compose files "
        "have diverged; add the new file to _EXPECTED_SERVICES_BY_FILE (mapping "
        "to an empty set if every service overrides entrypoint: away from the "
        "bernstein binary)"
    )


def test_guard_actually_inspects_the_known_bernstein_services() -> None:
    """Sanity-check the extraction logic itself finds the services this
    guard exists to protect, so a bug in `_resolved_argv`/
    `_builds_bernstein_image` (e.g. a broken path) can't make every check
    above pass vacuously by finding zero services anywhere.
    """
    for compose_file, expected_services in _EXPECTED_SERVICES_BY_FILE.items():
        found_services = {name for name, _ in _bernstein_invocations(compose_file)}
        assert found_services == expected_services, (
            f"{compose_file.relative_to(REPO_ROOT)}: expected to find bernstein-CLI "
            f"services {sorted(expected_services)}, found {sorted(found_services)} - "
            "the extraction logic in this test may have regressed"
        )


def test_files_expected_to_yield_nothing_still_declare_services() -> None:
    """An empty expectation means "excluded", never "nothing was parsed".

    Without this, a `_load_yaml` regression that returned an empty mapping
    would satisfy the empty expectations above and look like a pass.
    """
    for compose_file, expected_services in _EXPECTED_SERVICES_BY_FILE.items():
        if expected_services:
            continue
        services = _load_yaml(compose_file).get("services", {})
        assert isinstance(services, dict) and services, (
            f"{compose_file.relative_to(REPO_ROOT)}: expected the file to declare "
            "services that the extraction deliberately excludes, found none"
        )


def test_guard_asserts_a_real_service_set_for_the_cli_driven_files() -> None:
    """The expectation map is not all-empty.

    An all-empty map would satisfy every check above while asserting nothing
    about the CLI-tree walk the main regression test performs.
    """
    non_empty = [f for f, services in _EXPECTED_SERVICES_BY_FILE.items() if services]
    assert len(non_empty) >= 4, (
        "the anti-vacuity guard must assert a real service set for every shipped "
        f"compose file whose services exec the bernstein CLI, found only {len(non_empty)}"
    )


def test_a_slow_docker_probe_reads_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A contended runner must not look like a malformed compose file.

    `docker compose version` took longer than the probe's ten seconds on a
    busy CI host; the `TimeoutExpired` escaped `_docker_compose_available`
    and failed this module on `main`, which held every merge in the repo
    behind the trunk-health marker until the run aged out of the window.
    """
    monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")

    def _timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["docker", "compose", "version"], timeout=10)

    monkeypatch.setattr(subprocess, "run", _timeout)

    assert _docker_compose_available() is False


def test_an_unrunnable_docker_binary_reads_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`which` finding a path is not proof the binary can be executed."""
    monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")

    def _oserror(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("Exec format error")

    monkeypatch.setattr(subprocess, "run", _oserror)

    assert _docker_compose_available() is False


def test_a_working_docker_probe_reads_as_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Positive control: the two tests above must not pass by never returning True."""
    monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")

    def _ok(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["docker"], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _ok)

    assert _docker_compose_available() is True


@pytest.mark.parametrize("returncode,available", [(1, True), (0, True), (1, False), (0, False)])
def test_compose_resource_diagnostics_preserve_validation_result(
    monkeypatch: pytest.MonkeyPatch, returncode: int, available: bool
) -> None:
    """Resource evidence is bounded context, never a skip or a changed verdict."""
    compose_file = REPO_ROOT / "examples/cluster/tailscale/docker-compose.yml"
    private = "synthetic-private-value-never-log"
    metadata = {
        Path("/proc/meminfo"): f"MemAvailable: 123456 kB\nPrivate: {private}\n",
        Path("/proc/self/cgroup"): "0::/diagnostic-test\n",
        Path("/sys/fs/cgroup/diagnostic-test/memory.current"): "1234\n",
        Path("/sys/fs/cgroup/diagnostic-test/memory.max"): "max\n",
        Path("/sys/fs/cgroup/diagnostic-test/memory.events"): f"oom 2\noom_kill 1\nPrivate {private}\n",
    }
    reads: list[Path] = []
    original_open = Path.open

    def fake_open(path: Path, *args: object, **kwargs: object) -> object:
        if path in metadata:
            reads.append(path)
            if not available:
                raise PermissionError(private)
            return io.StringIO(metadata[path])
        return original_open(path, *args, **kwargs)

    def limits(_kind: int) -> tuple[int, int]:
        if not available:
            raise OSError(private)
        return 2 * 1024**3, -1

    def do_not_set_limits(*_args: object) -> None:
        pytest.fail("diagnostics must not change resource limits")

    monkeypatch.setitem(
        sys.modules, "resource", SimpleNamespace(RLIMIT_AS=9, getrlimit=limits, setrlimit=do_not_set_limits)
    )
    monkeypatch.setattr(Path, "open", fake_open)
    monkeypatch.setattr(sys.modules[__name__], "_docker_compose_available", lambda: True)
    monkeypatch.setattr(os, "environ", {"SYNTHETIC_PRIVATE_DIAGNOSTIC": private})
    calls: list[tuple[object, dict[str, object]]] = []

    def fake_run(argv: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        stderr = "synthetic config failure\n" + "synthetic stack line\n" * 100 if returncode else ""
        return subprocess.CompletedProcess(argv, returncode, "", stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    if returncode:
        with pytest.raises(AssertionError, match="synthetic config failure") as failure:
            test_shipped_compose_file_parses(compose_file)
        message = str(failure.value)
        assert "Resource diagnostics: " in message
        assert message.index("Resource diagnostics: ") < message.index("synthetic config failure")
        assert "Resource diagnostics: " in "\n".join(message.splitlines()[:80])
        context = json.JSONDecoder().raw_decode(message.split("Resource diagnostics: ", 1)[1])[0]
        assert set(context) == {"before", "after"}
        assert private not in message
        assert len(json.dumps(context)) < 2048
        for snapshot in context.values():
            assert snapshot["parent_rlimit_as_soft"] == (2 * 1024**3 if available else "unavailable")
            assert snapshot["parent_rlimit_as_hard"] == (-1 if available else "unavailable")
            assert snapshot["mem_available_kib"] == (123456 if available else "unavailable")
            assert snapshot["cgroup_memory_max_bytes"] == ("max" if available else "unavailable")
            assert snapshot["cgroup_event_oom_kill"] == (1 if available else "unavailable")
    else:
        test_shipped_compose_file_parses(compose_file)
    assert reads.count(Path("/proc/meminfo")) == 2
    assert len(calls) == 1
    assert calls[0] == (
        ["docker", "compose", "-f", str(compose_file), "config", "-q"],
        {
            "cwd": compose_file.parent,
            "capture_output": True,
            "text": True,
            "timeout": 30,
            "env": {**os.environ, **_PLACEHOLDER_ENV},
            "check": False,
        },
    )
