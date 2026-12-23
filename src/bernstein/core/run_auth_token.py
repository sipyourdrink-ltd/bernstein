"""Persist and read the auto-generated run Bearer token (issue #2794).

When the launcher starts a server without an operator-configured
``BERNSTEIN_AUTH_TOKEN`` it mints a bearer token and stores it for reuse. Historically
that token lived only in the launcher process environment, so any CLI monitor
invoked from a *different* shell (``status``/``recap``/``checkpoint``) or the
TUI poller could not authenticate and the server answered ``401`` - which the
client misreported as "server unreachable".

This module gives the token a workspace-local home: a ``0600`` file under
``.sdd/runtime`` that the launcher writes and out-of-process clients read as a
fallback. The file is created with restrictive permissions *from the start*
(never widen-then-narrow) following the same pattern as
:func:`bernstein.core.security.audit.load_or_create_audit_key`, and the token
value is never logged (see #2762 / #2763).

It also builds the headers every client sends to a task server
(:func:`auth_headers`), so server-side code that calls another task server -
the fleet aggregator - authenticates the same way the CLI does.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import stat
import sys
from pathlib import Path

from bernstein.core.defaults import SDD_AUTH_TOKEN

logger = logging.getLogger(__name__)

_TOKEN_FILE_MODE = 0o600

#: The operator's token. It opens every route for every task, so it stays with
#: the processes the operator runs and is never put in an agent's environment.
OPERATOR_TOKEN_ENV = "BERNSTEIN_AUTH_TOKEN"

#: The token issued to one agent, scoped to that agent's tasks. The spawner puts
#: it in the agent's environment, so a process that has it is an agent.
AGENT_TOKEN_ENV = "BERNSTEIN_AGENT_TOKEN"

#: The secret that signs hook events. It opens no other route.
HOOK_SECRET_ENV = "BERNSTEIN_HOOK_SECRET"


def run_auth_token_path(workdir: Path) -> Path:
    """Return the token file path for *workdir*.

    Args:
        workdir: Project root that owns the ``.sdd`` workspace.

    Returns:
        The workspace-relative ``.sdd/runtime/auth.token`` path resolved
        against *workdir*.
    """
    return workdir / SDD_AUTH_TOKEN


def persist_run_auth_token(workdir: Path, token: str) -> Path | None:
    """Write *token* to the run token file with ``0600`` permissions.

    The file is created restrictive-from-the-start via a temporary sibling
    opened with ``O_WRONLY|O_CREAT|O_EXCL`` and mode ``0600``, then atomically
    renamed over the target. This never exposes a widened-permission window
    and never leaves readers observing a half-written token. A fresh token
    supersedes any previous session's file. The token value is never logged.

    Args:
        workdir: Project root that owns the ``.sdd`` workspace.
        token: The Bearer token to persist.

    Returns:
        The path written, or ``None`` if persistence failed (best-effort:
        the launcher still keeps the token in its own environment).
    """
    target = run_auth_token_path(workdir)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("could not create runtime dir for auth token: %s", exc)
        return None

    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, _TOKEN_FILE_MODE)
    except OSError as exc:
        logger.warning("could not create auth token file: %s", exc)
        return None
    try:
        os.write(fd, token.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.replace(str(tmp), str(target))
    except OSError as exc:
        logger.warning("could not finalize auth token file: %s", exc)
        with contextlib.suppress(OSError):
            os.unlink(str(tmp))
        return None
    return target


def _is_safe_token_file_stat(st: os.stat_result, path: Path) -> bool:
    """Return True when *st* describes a regular file safely scoped to the current user."""
    if not stat.S_ISREG(st.st_mode):
        logger.warning("Refusing non-regular auth token file: %s", path)
        return False
    if sys.platform != "win32":
        if st.st_mode & 0o077:
            logger.warning(
                "Refusing auth token file with group/other permissions (%04o): %s",
                stat.S_IMODE(st.st_mode),
                path,
            )
            return False
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            logger.warning(
                "Refusing auth token file owned by uid %d (expected %d): %s",
                st.st_uid,
                os.getuid(),
                path,
            )
            return False
    return True


def read_run_auth_token(workdir: Path | None = None) -> str | None:
    """Read the persisted run token, if present and safely owned/scoped.

    Args:
        workdir: Project root to resolve the token file against. Defaults to
            the current working directory - the workspace a CLI monitor runs
            in.

    Returns:
        The stripped token string, or ``None`` when the file is absent,
        empty, unreadable, a symlink/non-regular file, or has unsafe
        permissions/ownership.
    """
    path = run_auth_token_path(workdir if workdir is not None else Path.cwd())
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not _is_safe_token_file_stat(st, path):
        return None

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), open_flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if not _is_safe_token_file_stat(fst, path):
        os.close(fd)
        return None
    try:
        with os.fdopen(fd, encoding="utf-8") as handle:
            token = handle.read(8192).strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None


def auth_token_from_env() -> str:
    """Return the token named by this process's environment, or ``""``.

    The agent token comes first: an agent presents the token scoped to its own
    tasks even where an operator token is also within reach.
    """
    return os.environ.get(AGENT_TOKEN_ENV, "") or os.environ.get(OPERATOR_TOKEN_ENV, "")


def derive_hook_secret(operator_token: str) -> str:
    """Return the hook-signing secret used when ``BERNSTEIN_HOOK_SECRET`` is unset.

    The server and the spawner run in separate processes and share only the
    operator token, so both derive the secret from it. The derivation is
    one-way: an agent that holds the secret can sign hook events and nothing
    else.
    """
    return hmac.new(operator_token.encode("utf-8"), b"bernstein-hook-secret-v1", hashlib.sha256).hexdigest()


#: Cloudflare Access service-token credentials. A central server published
#: through a Cloudflare tunnel behind an Access application rejects, at the
#: edge, every request that lacks both headers - before the server's own
#: bearer check ever runs.
ACCESS_CLIENT_ID_ENV = "CF_ACCESS_CLIENT_ID"
ACCESS_CLIENT_SECRET_ENV = "CF_ACCESS_CLIENT_SECRET"


def access_proxy_headers() -> dict[str, str]:
    """Return the Cloudflare Access service-token headers, when configured.

    Sent alongside (never instead of) the bearer token: Access only decides
    whether a request may reach the server at all. Both env vars must be set;
    with only one the request goes out without either, and the edge's 403
    shows the misconfiguration instead of a half-credential being sent.
    """
    client_id = os.environ.get(ACCESS_CLIENT_ID_ENV, "").strip()
    client_secret = os.environ.get(ACCESS_CLIENT_SECRET_ENV, "").strip()
    if client_id and client_secret:
        return {"CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": client_secret}
    return {}


def auth_headers(workdir: Path | None = None) -> dict[str, str]:
    """Return the Authorization header dict for talking to the local server.

    Resolution order (issue #2794):

    1. The ``BERNSTEIN_AGENT_TOKEN`` env var, which the spawner sets for an
       agent. It reaches only that agent's tasks.
    2. The ``BERNSTEIN_AUTH_TOKEN`` env var, when the caller inherited it.
    3. The persisted run token file under ``.sdd/runtime`` (written by the
       launcher when it auto-generates a token), so a monitor invoked from a
       shell that never inherited the launcher env still authenticates.

    Args:
        workdir: Workspace to resolve the token file against. Defaults to the
            current working directory - the workspace the monitor runs in.

    Returns:
        ``{"Authorization": "Bearer <token>"}`` when a token is found, else an
        empty dict, plus the :func:`access_proxy_headers` when the server sits
        behind Cloudflare Access.
    """
    headers = access_proxy_headers()
    token = auth_token_from_env() or read_run_auth_token(workdir or Path.cwd())
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers
