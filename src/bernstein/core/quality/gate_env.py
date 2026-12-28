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
import re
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
GATE_ENV_POLICY_VERSION = 2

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
        # --- Certificates ---
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "PIP_CERT",
        "NODE_EXTRA_CA_CERTS",
        "GIT_SSL_CAINFO",
        "CARGO_HTTP_CAINFO",
        # Use the certificate store of the system; uv renamed its switch.
        "NODE_USE_SYSTEM_CA",
        "UV_SYSTEM_CERTS",
        "UV_NATIVE_TLS",
        # --- Shared libraries ---
        "LD_LIBRARY_PATH",
        # --- Windows ---
        # Upper case because that is how ``os.environ`` spells every name there;
        # the agent list has some of these in mixed case only.
        "SYSTEMDRIVE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PROGRAMDATA",
        "ALLUSERSPROFILE",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "HOMEDRIVE",
        "HOMEPATH",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "OS",
        # --- Output and test behaviour ---
        "CI",
        "GITHUB_ACTIONS",
        "NO_COLOR",
        "FORCE_COLOR",
        "TZ",
        # --- Restrictions ---
        # Withholding one of these would let a command do more than before.
        "UV_OFFLINE",
        "UV_FROZEN",
        "UV_LOCKED",
        "UV_NO_SYNC",
        "UV_PYTHON_DOWNLOADS",
        "PIP_NO_INDEX",
        "npm_config_offline",
        "NPM_CONFIG_OFFLINE",
        "CARGO_NET_OFFLINE",
        "GOTOOLCHAIN",
        "GIT_TERMINAL_PROMPT",
        "GIT_ALLOW_PROTOCOL",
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

#: Say where packages and toolchains come from, in upper case. A token can sit
#: in any part of such a URL, or in the file the variable points to, so they are
#: withheld. Without them tools turn to the public registry, so that is a warning.
_PACKAGE_SOURCES: frozenset[str] = frozenset(
    {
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
        "UV_PYPY_INSTALL_MIRROR",
        "NPM_CONFIG_REGISTRY",
        "NPM_CONFIG_USERCONFIG",
        "PNPM_CONFIG_REGISTRY",
        "COREPACK_NPM_REGISTRY",
        "YARN_NPM_REGISTRY_SERVER",
        "GOPROXY",
        "GOPRIVATE",
        "GONOPROXY",
        "GOSUMDB",
        "GONOSUMDB",
        "RUSTUP_DIST_SERVER",
    }
)

#: The same for one npm scope or one Cargo registry.
_NAMED_PACKAGE_SOURCE = re.compile(r"P?NPM_CONFIG_@.+:REGISTRY|CARGO_REGISTRIES_.+_INDEX")

#: Start of the line a failed gate gets about withheld variables.
WITHHELD_HINT_PREFIX = "Environment variables withheld from this gate: "
_HINT_NAMES = 6
_HINT_NAME_CHARS = 48

#: Set by the shell itself; not worth reporting.
_SHELL_BOOKKEEPING: frozenset[str] = frozenset({"_", "PWD", "OLDPWD", "SHLVL"})


def _never_passed(name: str) -> bool:
    upper = name.upper()
    return upper in _NEVER_PASSED or upper.startswith(_NEVER_PASSED_PREFIX)


def _is_package_source(name: str) -> bool:
    upper = name.upper()
    return upper in _PACKAGE_SOURCES or _NAMED_PACKAGE_SOURCE.fullmatch(upper) is not None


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

    def build(self) -> tuple[dict[str, str], set[str]]:
        """Return the environment for one command of this run and the names withheld.

        The names leave out shell bookkeeping and what no setting can pass.
        """
        source = dict(os.environ)
        env = build_gate_env(self._passthrough, base_env=source)
        withheld = {name for name in source.keys() - env.keys() - _SHELL_BOOKKEEPING if not _never_passed(name)}
        with self._lock:
            first, self._reported = not self._reported, True
        if first:
            self._report(withheld)
        return env, withheld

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
        sources = sorted(filter(_is_package_source, withheld))
        if sources:
            logger.warning(
                "Gate commands run without %s, so tools may use a public registry instead of yours. "
                "To keep yours, list the name under quality_gates.env_passthrough.",
                ", ".join(sources),
            )
        names = sorted(withheld.difference(sources))
        if names:
            logger.info(
                "Gate commands run without these environment variables: %s. "
                "If a gate needs one, list its name under quality_gates.env_passthrough.",
                ", ".join(names),
            )


# Gates run in worker threads and reach their subprocess calls through several
# modules, so the policy travels in the context of the run. Outside a run the
# default applies: no passthrough.
_current: ContextVar[tuple[GateEnvironment, set[str]] | None] = ContextVar("bernstein_gate_environment", default=None)


@contextmanager
def gate_env_scope(environment: GateEnvironment) -> Generator[set[str]]:
    """Apply *environment* to the gate commands started in this context.

    Yields the names withheld from those commands; empty until one starts.
    """
    withheld: set[str] = set()
    token = _current.set((environment, withheld))
    try:
        yield withheld
    finally:
        _current.reset(token)


def current_gate_env() -> dict[str, str]:
    """Return the environment a gate command started here has to run with."""
    current = _current.get()
    if current is None:
        return build_gate_env()
    environment, withheld_in_scope = current
    env, withheld = environment.build()
    withheld_in_scope |= withheld
    return env


def withheld_hint(withheld: Iterable[str], details: str) -> str:
    """Return one line for a failed gate, naming a few of the *withheld* variables.

    Names the output in *details* mentions come first, then package sources. The
    line reaches the agent that repairs the failure, so it states a fact and
    does not ask for a configuration change.
    """
    names = sorted(withheld, key=lambda name: (name not in details, not _is_package_source(name), name))
    shown = ", ".join(name[:_HINT_NAME_CHARS] for name in names[:_HINT_NAMES])
    more = f" and {len(names) - _HINT_NAMES} more" if len(names) > _HINT_NAMES else ""
    return f"{WITHHELD_HINT_PREFIX}{shown}{more} (see quality_gates.env_passthrough)"
