"""Per-role adapter deny-list policy.

The existing per-role tool deny-list (``claude_permission_profiles.py``)
operates at the *tool* granularity ("backend role can't run ``Bash``")
but cannot say "security role cannot spawn the cloud-LLM
``claude_routine`` adapter". This module adds the missing layer: a role
→ allow-list of adapters, enforced at the adapter-spawn site
(``bernstein.adapters.registry.get_adapter``).

Default semantics - back-compat:

* Empty allow-list for a role = **all adapters allowed**. Existing operators
  see no behaviour change after the policy module loads.
* A non-empty allow-list = strict - any adapter not on the list raises
  :exc:`RoleAdapterDenied` and emits a structured ``role.adapter.denied``
  audit event.
* An optional ``*`` entry applies to roles with no named entry. Its empty
  allow-list denies every adapter; omitting it preserves the defaults above.

Mapping to standards:

* AIGF ``CTRL-SEGREGATION-OF-DUTIES``.
* SR 11-7 §V.4 segregation of duties.
* ISO 42001 cl. 7.5.3 control of documented information / role-based
  access.

The module is intentionally light: a single dataclass + a global accessor.
The ``get_policy`` / ``set_policy`` pair lets the CLI mutate the in-process
state without forcing every caller to thread the policy through their
arguments.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

from bernstein.core.persistence.anchored_read import ANCHORED_OPEN_SUPPORTED, open_anchored
from bernstein.core.security.path_containment import PathContainmentError, contained_subpath

if TYPE_CHECKING:
    from collections.abc import Mapping

    from bernstein.core.security.audit import AuditLog

logger = logging.getLogger(__name__)

#: Audit event type emitted when a deny is enforced. Shipped as a constant so
#: log analysers can grep for it without recompiling.
ADAPTER_DENY_EVENT_TYPE: str = "role.adapter.denied"


class RolePolicyError(RuntimeError):
    """Base error for per-role adapter policy configuration and enforcement."""


class RoleAdapterDenied(RolePolicyError):
    """Raised when a role attempts to spawn an adapter outside its allow-list.

    Carries the role name and adapter id so call sites can format errors
    consistently.
    """

    def __init__(self, role: str, adapter: str, *, allowed: tuple[str, ...]) -> None:
        self.role = role
        self.adapter = adapter
        self.allowed = allowed
        msg = (
            f"role {role!r} is not allowed to spawn adapter {adapter!r}; allowed adapters: {sorted(allowed) or 'none'}"
        )
        super().__init__(msg)


class RolePolicyConfigError(RoleAdapterDenied):
    """Raised when a persisted role-adapter policy file is unreadable or malformed.

    Subclasses :class:`RoleAdapterDenied` so runtime dispatch gates fail closed
    before any adapter, worktree, or process side effects occur.
    """

    def __init__(self, path: Path, reason: str, *, role: str = "*", adapter: str = "*") -> None:
        self.path = path
        self.reason = reason
        self.role = role
        self.adapter = adapter
        self.allowed = ()
        RolePolicyError.__init__(self, f"invalid role-adapter policy at {path}: {reason}")


@dataclass(frozen=True, slots=True)
class RolePolicy:
    """Per-role adapter allow-list policy.

    Attributes:
        per_role_allowlists: ``{role: (adapter, ...)}``. Empty tuple for a
            role = all adapters allowed (back-compat). Roles missing from
            the map use the optional ``*`` default. An empty default denies
            every adapter; an absent default keeps unlisted roles unrestricted.
    """

    per_role_allowlists: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def is_allowed(self, role: str, adapter: str) -> bool:
        """Return True iff *role* may spawn *adapter* under this policy."""
        if role != "*" and role in self.per_role_allowlists:
            allowed = self.per_role_allowlists[role]
            return not allowed or adapter in allowed
        default = self.per_role_allowlists.get("*")
        return default is None or adapter in default

    def allowed_for(self, role: str) -> tuple[str, ...]:
        """Return the named or default list; use ``is_allowed`` for its meaning.

        Empty named lists are unrestricted; an empty default denies all.
        """
        return tuple(self.per_role_allowlists.get(role, self.per_role_allowlists.get("*", ())))

    def to_dict(self) -> dict[str, list[str]]:
        """Serialise to a JSON-safe dict (sorted for determinism)."""
        return {role: sorted(allowed) for role, allowed in sorted(self.per_role_allowlists.items())}

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> RolePolicy:
        """Build a :class:`RolePolicy` from a JSON-shaped mapping.

        Args:
            data: ``{role: [adapter, ...]}``. Empty list / non-list values
                are normalised to an empty tuple (unrestricted for a named
                role, deny-all for the ``*`` default).

        Returns:
            A frozen :class:`RolePolicy`.
        """
        normalised: dict[str, tuple[str, ...]] = {}
        for role, allowed in data.items():
            if isinstance(allowed, (list, tuple, set)):
                normalised[role] = tuple(sorted({str(a) for a in allowed}))
            else:
                normalised[role] = ()
        return cls(per_role_allowlists=normalised)

    @classmethod
    def from_persisted_dict(
        cls, data: object, *, source: Path = Path(".sdd/security/role_adapter_policy.json")
    ) -> RolePolicy:
        """Validate and build a :class:`RolePolicy` from decoded persisted JSON.

        Unlike :meth:`from_dict` (kept lenient for programmatic callers),
        persisted policy files fail closed on any structural or type error so a
        malformed allow-list (such as ``{"docs": "codex"}``) never silently
        degrades to unrestricted access.
        """
        if not isinstance(data, dict):
            raise RolePolicyConfigError(
                source,
                f"expected top-level JSON object, got {type(data).__name__}",
            )
        normalised: dict[str, tuple[str, ...]] = {}
        for role, allowed in data.items():
            if not isinstance(role, str) or not role.strip():
                raise RolePolicyConfigError(
                    source,
                    f"role key must be a non-empty string, got {role!r}",
                )
            if role != role.strip():
                raise RolePolicyConfigError(
                    source,
                    f"role key must not contain leading or trailing whitespace, got {role!r}",
                )
            if not isinstance(allowed, list):
                raise RolePolicyConfigError(
                    source,
                    f"allow-list for role {role!r} must be a JSON array of adapter names, got {type(allowed).__name__}",
                )
            entries: set[str] = set()
            for index, adapter in enumerate(allowed):
                if not isinstance(adapter, str) or not adapter.strip():
                    raise RolePolicyConfigError(
                        source,
                        f"allow-list entry {index} for role {role!r} must be a non-empty string, got {adapter!r}",
                    )
                entries.add(adapter.strip())
            normalised[role] = tuple(sorted(entries))
        return cls(per_role_allowlists=normalised)


# ---------------------------------------------------------------------------
# Global accessor
# ---------------------------------------------------------------------------


_state_lock = threading.Lock()
_active_policy: RolePolicy = RolePolicy()


def get_policy() -> RolePolicy:
    """Return the currently-active policy (default: empty / unrestricted)."""
    with _state_lock:
        return _active_policy


def set_policy(policy: RolePolicy) -> RolePolicy:
    """Install a new active policy. Returns the previous one."""
    global _active_policy
    with _state_lock:
        previous = _active_policy
        _active_policy = policy
    return previous


def reset_policy() -> None:
    """Reset to the default (empty / unrestricted) policy. Used by tests."""
    set_policy(RolePolicy())


# ---------------------------------------------------------------------------
# Persistence helpers (CLI uses these - keeps the CLI itself trivial)
# ---------------------------------------------------------------------------


#: Default location for the JSON policy file.
DEFAULT_POLICY_PATH: Path = Path(".sdd/security/role_adapter_policy.json")

#: Maximum size accepted for a persisted policy file (1 MiB).
MAX_POLICY_FILE_BYTES: int = 1024 * 1024


def discover_workspace_root(start: Path | None = None) -> Path:
    """Discover the enclosing Bernstein workspace root for *start* (or ``Path.cwd()``).

    Walks upward looking for an existing ``.sdd``, ``.git``, or ``bernstein.yaml``
    marker while stopping before ``Path.home()``, the system temp root, or a
    hidden dot-directory boundary so uninitialised subdirectories inside home or
    temporary directories do not escape to ``~/.sdd``.
    """
    current = (start if start is not None else Path.cwd()).resolve()
    with contextlib.suppress(RuntimeError, OSError):
        home_dir: Path | None = Path.home().resolve()
    if "home_dir" not in locals():
        home_dir = None
    with contextlib.suppress(OSError):
        tmp_root: Path | None = Path(tempfile.gettempdir()).resolve()
    if "tmp_root" not in locals():
        tmp_root = None

    candidate = current
    while True:
        if (candidate / ".sdd").is_dir() or (candidate / ".git").exists() or (candidate / "bernstein.yaml").is_file():
            return candidate
        parent = candidate.parent
        if parent == candidate:
            break
        if (home_dir is not None and parent == home_dir) or (tmp_root is not None and parent == tmp_root):
            break
        if candidate.name.startswith("."):
            break
        candidate = parent
    return current


def resolve_cli_policy_path(policy_file: Path = DEFAULT_POLICY_PATH, *, cwd: Path | None = None) -> Path:
    """Resolve the CLI ``--policy-file`` argument to an absolute path.

    When the default relative ``.sdd/security/role_adapter_policy.json`` path is
    used from a project subdirectory, resolves it against
    :func:`discover_workspace_root` so CLI commands (`show`, `set`, `test`) and
    runtime `AgentSpawner` dispatch agree on the same policy file.
    """
    if policy_file.is_absolute():
        return policy_file
    base_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    if policy_file == DEFAULT_POLICY_PATH:
        return discover_workspace_root(base_cwd) / policy_file
    return base_cwd / policy_file


def load_policy_file(
    path: Path = DEFAULT_POLICY_PATH,
    *,
    workdir: Path | None = None,
    strict: bool = False,
) -> RolePolicy:
    """Load a policy from disk; return the empty policy when no file exists.

    Args:
        path: JSON file with the ``{role: [adapter, ...]}`` shape.
        workdir: Optional workspace root used to anchor relative *path* lookups.
        strict: When ``True``, unreadable, symlinked, non-regular, or mistyped
            policy files raise :exc:`RolePolicyConfigError` instead of falling
            back to an unrestricted policy.

    Returns:
        A :class:`RolePolicy`.
    """
    if strict:
        return load_persisted_policy(workdir, path=path)
    if not path.is_file():
        return RolePolicy()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("role_adapter_policy: failed to load %s - %s", path, exc)
        return RolePolicy()
    if not isinstance(data, dict):
        logger.warning("role_adapter_policy: %s does not contain a JSON object", path)
        return RolePolicy()
    return RolePolicy.from_dict(data)


def save_policy_file(policy: RolePolicy, path: Path = DEFAULT_POLICY_PATH) -> Path:
    """Atomically persist *policy* to *path* as canonical sorted JSON."""
    if path.is_symlink():
        raise RolePolicyConfigError(path, "refusing to write policy through a symlink")
    if path.exists() and not path.is_file():
        raise RolePolicyConfigError(path, "refusing to overwrite non-regular policy path")
    parent = path.parent
    if parent.is_symlink():
        raise RolePolicyConfigError(path, "refusing to write policy inside a symlinked parent directory")
    if not path.is_absolute():
        cursor = Path.cwd()
        for part in PurePath(parent).parts:
            if part in ("", "."):
                continue
            cursor = cursor / part
            if cursor.is_symlink():
                raise RolePolicyConfigError(path, f"refusing symlinked policy directory component {part!r}")
    parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(policy.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            view = memoryview(payload)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        if path.is_symlink():
            raise RolePolicyConfigError(path, "refusing to replace a symlink at policy path")
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return path


def _open_persisted_policy_fd(
    workdir: Path | None,
    path: Path | None,
) -> tuple[int | None, Path]:
    """Open the persisted policy file strictly, returning ``(None, path)`` only on genuine absence."""
    target = path if path is not None else DEFAULT_POLICY_PATH

    if not target.is_absolute():
        base = workdir if workdir is not None else Path.cwd()
        display_path = base / target
        if base.is_symlink() and not base.exists():
            raise RolePolicyConfigError(display_path, "workspace root is a broken symlink")
        try:
            contained_subpath(base, str(target), label="role-adapter policy")
        except PathContainmentError as exc:
            raise RolePolicyConfigError(display_path, str(exc)) from exc
        parts = tuple(p for p in PurePath(target).parts if p not in ("", "."))
        if not parts:
            raise RolePolicyConfigError(display_path, "policy path must name a file")
        if not ANCHORED_OPEN_SUPPORTED:
            cursor = base
            for part in parts:
                cursor = cursor / part
                if cursor.is_symlink():
                    raise RolePolicyConfigError(display_path, f"refusing symlink component {part!r}")
        try:
            fd = open_anchored(base, *parts, flags=os.O_RDONLY, require_regular_file=True)
        except FileNotFoundError:
            return None, display_path
        except (OSError, ValueError) as exc:
            raise RolePolicyConfigError(display_path, f"cannot open policy file: {exc}") from exc
        return fd, display_path

    display_path = target
    if workdir is not None:
        base_real = os.path.realpath(workdir)
        base_prefix = os.path.join(base_real, "")
        resolved = os.path.realpath(target)
        if not resolved.startswith(base_prefix):
            raise RolePolicyConfigError(display_path, "policy path resolves outside workspace root")
    if target.is_symlink():
        raise RolePolicyConfigError(display_path, "policy path must not be a symlink")
    if target.parent.is_symlink():
        raise RolePolicyConfigError(display_path, "policy parent directory must not be a symlink")
    if not target.name:
        raise RolePolicyConfigError(display_path, "policy path is not a regular file")
    try:
        fd = open_anchored(target.parent, target.name, flags=os.O_RDONLY, require_regular_file=True)
    except FileNotFoundError:
        return None, display_path
    except (OSError, ValueError) as exc:
        raise RolePolicyConfigError(display_path, f"cannot open policy file: {exc}") from exc
    return fd, display_path


def load_persisted_policy(
    workdir: Path | None = None,
    *,
    path: Path | None = None,
) -> RolePolicy:
    """Strictly load a persisted policy file; fail closed on any unreadable or malformed input.

    Genuine absence (``ENOENT`` on a non-symlink path) returns an empty
    :class:`RolePolicy` so unconfigured workspaces stay backwards-compatible.
    Any symlink escape, non-regular file, read error, invalid UTF-8, invalid
    JSON, or schema mismatch raises :exc:`RolePolicyConfigError`.
    """
    fd, display_path = _open_persisted_policy_fd(workdir, path)
    if fd is None:
        return RolePolicy()

    chunks: list[bytes] = []
    total_bytes = 0
    try:
        st = os.fstat(fd)
        if st.st_size > MAX_POLICY_FILE_BYTES:
            raise RolePolicyConfigError(
                display_path,
                f"policy file size {st.st_size} exceeds {MAX_POLICY_FILE_BYTES}-byte limit",
            )
        while chunk := os.read(fd, min(65536, MAX_POLICY_FILE_BYTES + 1 - total_bytes)):
            chunks.append(chunk)
            total_bytes += len(chunk)
            if total_bytes > MAX_POLICY_FILE_BYTES:
                raise RolePolicyConfigError(
                    display_path,
                    f"policy file exceeds {MAX_POLICY_FILE_BYTES}-byte limit",
                )
    except OSError as exc:
        raise RolePolicyConfigError(display_path, f"cannot read policy file: {exc}") from exc
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)

    raw_bytes = b"".join(chunks)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RolePolicyConfigError(display_path, f"policy file is not valid UTF-8: {exc}") from exc

    try:
        decoded = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RolePolicyConfigError(display_path, f"policy file is not valid JSON: {exc}") from exc

    return RolePolicy.from_persisted_dict(decoded, source=display_path)


# ---------------------------------------------------------------------------
# Enforcement
# ---------------------------------------------------------------------------


def enforce(
    role: str,
    adapter: str,
    *,
    audit_log: AuditLog | None = None,
    actor: str = "orchestrator",
    policy: RolePolicy | None = None,
) -> None:
    """Enforce the allow-list for *role* spawning *adapter*.

    Args:
        role: The effective role of the spawn site (``backend``, ``security``,
            etc.). Free-form string - unrecognised roles use the optional
            ``*`` default, or remain unrestricted when it is absent.
        adapter: Adapter id (e.g. ``claude``, ``aider``, ``mock``).
        audit_log: Optional :class:`AuditLog`. When provided, a deny emits a
            ``role.adapter.denied`` event into the HMAC chain.
        actor: Audit-event actor field. Defaults to ``"orchestrator"``.
        policy: Override the global policy (useful in tests).

    Raises:
        RoleAdapterDenied: If *adapter* is not on *role*'s allow-list.
    """
    effective = policy if policy is not None else get_policy()
    if effective.is_allowed(role, adapter):
        return

    allowed = effective.allowed_for(role)
    if audit_log is not None:
        try:
            audit_log.log(
                ADAPTER_DENY_EVENT_TYPE,
                actor,
                "adapter",
                adapter,
                {
                    "role": role,
                    "adapter": adapter,
                    "allowed_adapters": list(allowed),
                    "reason": "not in role allow-list",
                },
            )
        except Exception as exc:
            logger.warning("role_adapter_policy: audit emit failed for %s/%s - %s", role, adapter, exc)
    raise RoleAdapterDenied(role=role, adapter=adapter, allowed=allowed)


def enforce_for_workdir(
    role: str,
    adapter: str,
    *,
    workdir: Path | None = None,
    adapter_aliases: tuple[str, ...] = (),
    audit_log: AuditLog | None = None,
    actor: str = "orchestrator",
) -> None:
    """Enforce the workspace's persisted policy (plus any active in-process policy).

    Reads ``<workdir>/.sdd/security/role_adapter_policy.json`` strictly on each
    call so policy edits on disk apply immediately without a stale cache and
    malformed files fail closed before any spawn side effects. When an
    in-process policy was also installed via :func:`set_policy`, both policies
    must allow the spawn.
    """
    effective_workdir = workdir if workdir is not None else Path.cwd()

    def _resolve_audit_log() -> AuditLog | None:
        if audit_log is not None:
            return audit_log
        try:
            from bernstein.core.security.audit import AuditLog as _AuditLog

            return _AuditLog(audit_dir=effective_workdir / ".sdd" / "audit")
        except Exception as exc:
            logger.debug("role_adapter_policy: audit ctor failed (%s); deny will not be logged", exc)
            return None

    try:
        persisted = load_policy_file(workdir=effective_workdir, strict=True)
    except RolePolicyConfigError as exc:
        exc.role = role
        exc.adapter = adapter
        resolved_log = _resolve_audit_log()
        if resolved_log is not None:
            try:
                resolved_log.log(
                    ADAPTER_DENY_EVENT_TYPE,
                    actor,
                    "adapter",
                    adapter,
                    {
                        "role": role,
                        "adapter": adapter,
                        "allowed_adapters": [],
                        "reason": f"invalid persisted policy: {exc.reason}",
                    },
                )
            except Exception as audit_exc:
                logger.warning("role_adapter_policy: audit emit failed for %s/%s - %s", role, adapter, audit_exc)
        raise

    candidates = tuple(dict.fromkeys((adapter, *(alias for alias in adapter_aliases if alias)))) or (adapter,)
    policies_to_check: list[RolePolicy] = [persisted]
    in_memory = get_policy()
    if in_memory.per_role_allowlists:
        policies_to_check.append(in_memory)

    for active_policy in policies_to_check:
        if any(active_policy.is_allowed(role, candidate) for candidate in candidates):
            continue
        enforce(
            role,
            adapter,
            audit_log=_resolve_audit_log(),
            actor=actor,
            policy=active_policy,
        )


def check(role: str, adapter: str, *, policy: RolePolicy | None = None) -> bool:
    """Non-raising variant of :func:`enforce` for read-only callers.

    Returns True when the spawn would be allowed; False otherwise.
    """
    effective = policy if policy is not None else get_policy()
    return effective.is_allowed(role, adapter)
