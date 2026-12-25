"""Environment for the commands quality gates run.

A gate command runs code an agent wrote: its tests, its ``conftest.py``, its
build scripts. It gets the variables tools need to start, find their caches and
reach the network, plus the names an operator lists under
``quality_gates.env_passthrough``. Everything else is withheld, and Bernstein's
own credentials are withheld even when listed.

This is not a sandbox. The command still runs as the same user on the same host
and can read any file that user can read.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from bernstein.adapters.env_isolation import build_filtered_env
from bernstein.core.run_auth_token import AGENT_TOKEN_ENV, HOOK_SECRET_ENV, OPERATOR_TOKEN_ENV

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Mapping

logger = logging.getLogger(__name__)

#: Part of the gate cache key. Raise it when the lists below change, so results
#: produced under the old environment are not reused.
GATE_ENV_POLICY_VERSION = 1

#: Kept for gates on top of what every agent gets.
_GATE_ALLOWLIST: frozenset[str] = frozenset(
    {
        # --- Python tools ---
        "UV_CACHE_DIR",
        "UV_PYTHON",
        "UV_PYTHON_INSTALL_DIR",
        "UV_PROJECT_ENVIRONMENT",
        "UV_LINK_MODE",
        "PIP_CACHE_DIR",
        "PYENV_ROOT",
        "PYTHONDONTWRITEBYTECODE",
        # --- Node tools ---
        "npm_config_cache",
        "NPM_CONFIG_CACHE",
        "YARN_CACHE_FOLDER",
        "PNPM_HOME",
        "COREPACK_HOME",
        # --- Rust, Go, Java ---
        "CARGO_HOME",
        "CARGO_TARGET_DIR",
        "RUSTUP_HOME",
        "RUSTUP_TOOLCHAIN",
        "GOROOT",
        "GOPATH",
        "GOCACHE",
        "GOMODCACHE",
        "JAVA_HOME",
        "MAVEN_HOME",
        "GRADLE_HOME",
        "GRADLE_USER_HOME",
        # --- Proxies ---
        # A proxy URL can hold a password. Without it no tool behind the proxy
        # can download anything, so it stays.
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        # --- Certificates (paths) ---
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "PIP_CERT",
        "NODE_EXTRA_CA_CERTS",
        "GIT_SSL_CAINFO",
        "CARGO_HTTP_CAINFO",
        # --- Windows ---
        # Upper case because that is how ``os.environ`` spells every name there;
        # the agent list has some of these in mixed case only.
        "SYSTEMDRIVE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PROGRAMDATA",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "HOMEDRIVE",
        "HOMEPATH",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        # --- Output and test behaviour ---
        "CI",
        "NO_COLOR",
        "FORCE_COLOR",
        "TZ",
        # --- Restrictions ---
        # Withholding one of these would let a command do more than before.
        "UV_OFFLINE",
        "UV_FROZEN",
        "UV_LOCKED",
        "UV_NO_SYNC",
        "CARGO_NET_OFFLINE",
        "BERNSTEIN_NETWORK_POLICY",
        "BERNSTEIN_PROFILE_MODE",
        "BERNSTEIN_SOVEREIGN_MODE",
    }
)

#: Agents get these; a gate gets them only through the passthrough.
_NOT_FOR_GATES: frozenset[str] = frozenset({"SSH_AUTH_SOCK"})

#: Bernstein's own credentials. No configuration hands them to a gate.
_NEVER_PASSED: frozenset[str] = frozenset({OPERATOR_TOKEN_ENV, AGENT_TOKEN_ENV, HOOK_SECRET_ENV})
_NEVER_PASSED_PREFIX = "CF_ACCESS_"

#: Set by the shell itself; not worth reporting.
_SHELL_BOOKKEEPING: frozenset[str] = frozenset({"_", "PWD", "OLDPWD", "SHLVL"})


def _never_passed(name: str) -> bool:
    upper = name.upper()
    return upper in _NEVER_PASSED or upper.startswith(_NEVER_PASSED_PREFIX)


def build_gate_env(passthrough: Iterable[str] = (), *, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the environment for one gate command.

    Args:
        passthrough: Extra variable names the operator allows.
        base_env: Environment to filter; defaults to ``os.environ``.

    Returns:
        A new dict without the operator token, an agent token, the hook secret
        or ``CF_ACCESS_*``, whatever *passthrough* says.
    """
    listed = set(passthrough)
    if os.name == "nt":
        listed |= {name.upper() for name in listed}
    env = build_filtered_env(_GATE_ALLOWLIST | listed, base_env=base_env)
    dropped = _NOT_FOR_GATES - listed
    return {name: value for name, value in env.items() if name not in dropped and not _never_passed(name)}


class GateEnvironment:
    """The environment policy of one gate run.

    Reports what it withholds the first time a command asks for an environment,
    so a run logs it once and a run that starts no command logs nothing.
    """

    def __init__(self, passthrough: Iterable[str] = ()) -> None:
        self._passthrough = frozenset(passthrough)
        self._reported = False
        self._lock = threading.Lock()

    def build(self) -> dict[str, str]:
        """Return the environment for one command of this run."""
        source = dict(os.environ)
        env = build_gate_env(self._passthrough, base_env=source)
        with self._lock:
            first, self._reported = not self._reported, True
        if first:
            self._report(source.keys() - env.keys())
        return env

    def cache_key(self) -> dict[str, object]:
        """Return the part of a gate cache key that depends on the environment.

        Names only, with whether each one is set: a gate that failed because a
        listed variable was missing has to run again once it is there.
        """
        return {
            "policy": GATE_ENV_POLICY_VERSION,
            "passthrough": {name: name in os.environ for name in sorted(self._passthrough)},
        }

    def _report(self, withheld: set[str]) -> None:
        """Log the names of the *withheld* variables, never their values."""
        ignored = sorted(name for name in self._passthrough if _never_passed(name))
        if ignored:
            logger.warning(
                "quality_gates.env_passthrough lists %s, which gate commands never receive", ", ".join(ignored)
            )
        names = sorted(name for name in withheld - _SHELL_BOOKKEEPING if not _never_passed(name))
        if names:
            logger.info(
                "Gate commands run without these environment variables: %s. "
                "If a gate needs one, list its name under quality_gates.env_passthrough.",
                ", ".join(names),
            )


# Gates run in worker threads and reach their subprocess calls through several
# modules, so the policy travels in the context of the run. Outside a run the
# default applies: no passthrough.
_current: ContextVar[GateEnvironment | None] = ContextVar("bernstein_gate_environment", default=None)


@contextmanager
def gate_env_scope(environment: GateEnvironment) -> Generator[None]:
    """Apply *environment* to the gate commands started in this context."""
    token = _current.set(environment)
    try:
        yield
    finally:
        _current.reset(token)


def current_gate_env() -> dict[str, str]:
    """Return the environment a gate command started here has to run with."""
    environment = _current.get()
    return environment.build() if environment is not None else build_gate_env()
