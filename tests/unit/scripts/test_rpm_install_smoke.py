"""Exercise the smoke's shell entry point with synthetic Docker/DNF boundaries.

These tests verify arguments, both container shells and failure propagation.
The real four-platform RPM builds/installations remain the release gate.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="requires POSIX bash")
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "rpm_install_smoke.sh"

# The Docker boundary runs the received build/install shell unchanged. Only
# external tools and the container's /src and /out mounts are synthetic.
_DOCKER = r"""
import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
if args[0] != "run":
    sys.exit(0)
env = os.environ.copy()
i = 1
offline = False
while args[i].startswith("-"):
    flag = args[i]
    i += 1
    if flag in ("-v", "-e", "--name", "--network"):
        value = args[i]
        i += 1
        if flag == "-e":
            key, value = value.split("=", 1)
            env[key] = value
        elif flag == "-v" and value.endswith(":/out"):
            env["SMOKE_OUT"] = value[:-5]
        elif flag == "--network":
            offline = value == "none"
command = args[i + 1:]
if offline:
    if command[0] == "bash" and env["FAIL_VERIFY"] == "1":
        # Return the script Docker actually received along with the diagnostic.
        print(sys.stdin.read(), file=sys.stderr)
        sys.exit("synthetic version mismatch")
    print("4.1.1")
    sys.exit(0)
if command[0] == "chown":
    sys.exit(0)
sys.exit(subprocess.run(command, env=env, check=False).returncode)
"""

_BASH_ENV = r"""
cd() { :; }
dnf() {
    printf '%s\n' "$*" >> "$DNF_LOG"
    if [ "$(wc -l < "$DNF_LOG")" -eq "$FAIL_DNF_CALL" ]; then
        echo "synthetic DNF failure" >&2
        return 28
    fi
}
python3() {
    if [ "$1" = "-c" ]; then
        [ "$OLD_PYTHON" = "0" ]
    else
        printf '/out/srpm/bernstein.src.rpm\n'
    fi
}
python3.12() { printf '/out/srpm/bernstein.src.rpm\n'; }
rpmbuild() {
    mkdir -p "$SMOKE_OUT/rpms/x86_64"
    printf 'synthetic RPM\n' > "$SMOKE_OUT/rpms/x86_64/bernstein.rpm"
}
rpm() { printf 'bernstein-4.1.1\n'; }
"""


def _run(tmp_path: Path, *, old_python: bool, fail_dnf_call: int = 0, fail_verify: bool = False):
    docker = tmp_path / "docker"
    docker.write_text(f"#!{sys.executable}\n" + _DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    shell_env = tmp_path / "shell-env"
    shell_env.write_text(_BASH_ENV, encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "BASH_ENV": str(shell_env),
        "DNF_LOG": str(tmp_path / "dnf.jsonl"),
        "DOCKER_LOG": str(tmp_path / "docker.jsonl"),
        "FAIL_DNF_CALL": str(fail_dnf_call),
        "FAIL_VERIFY": str(int(fail_verify)),
        "OLD_PYTHON": str(int(old_python)),
    }
    result = subprocess.run(
        ["bash", str(_SCRIPT), "synthetic:epel9" if old_python else "synthetic:fedora", "4.1.1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    dnf_calls = (tmp_path / "dnf.jsonl").read_text(encoding="utf-8").splitlines()
    docker_calls = [json.loads(line) for line in (tmp_path / "docker.jsonl").read_text(encoding="utf-8").splitlines()]
    return result, dnf_calls, docker_calls


@pytest.mark.parametrize("old_python", [False, True], ids=["fedora", "epel9"])
def test_download_policy_reaches_every_dnf_process(tmp_path: Path, old_python: bool) -> None:
    result, dnf_calls, docker_calls = _run(tmp_path, old_python=old_python)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(dnf_calls) == (4 if old_python else 3)
    for call in dnf_calls:
        assert "--setopt=minrate=32768" in call.split(), call
        assert "--setopt=timeout=30" in call.split(), call
    assert any("builddep" in call.split() for call in dnf_calls)
    assert "/rpms/" in dnf_calls[-1]
    if old_python:
        assert "python3.12" in dnf_calls[1].split()
    offline = [call for call in docker_calls if "--network" in call]
    assert len(offline) == 3
    assert all(call[call.index("--network") + 1] == "none" for call in offline)


def test_offline_verifier_receives_literal_script_and_propagates_failure(tmp_path: Path) -> None:
    result, _, docker_calls = _run(tmp_path, old_python=False, fail_verify=True)
    assert result.returncode != 0
    assert "synthetic version mismatch" in result.stdout
    assert 'case "${VENV_BIN}" in' in result.stdout
    assert '"${VENV_BIN}/python" - "${SMOKE_VERSION}"' in result.stdout
    assert not any("--help" in call for call in docker_calls)
    assert "OK - installed RPM" not in result.stdout


@pytest.mark.parametrize("fail_dnf_call", [1, 2, 3, 4], ids=["bootstrap", "python312", "builddep", "install"])
def test_dnf_failure_cannot_become_a_successful_smoke(tmp_path: Path, fail_dnf_call: int) -> None:
    result, dnf_calls, docker_calls = _run(tmp_path, old_python=True, fail_dnf_call=fail_dnf_call)
    assert result.returncode != 0
    assert "synthetic DNF failure" in result.stderr
    assert len(dnf_calls) == fail_dnf_call
    assert not any("--network" in call for call in docker_calls)
    assert "OK - installed RPM" not in result.stdout
