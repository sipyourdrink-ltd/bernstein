"""Open a file below a trusted root without following a symlink on the way.

``O_NOFOLLOW`` refuses a symlink at the **final** path component only.  A
store that shards its files into subdirectories therefore keeps an opening: a
symlink planted at a parent component -- ``.sdd/cas/ab/`` for a CAS blob --
is still followed, and the read lands wherever it points.

:func:`open_anchored` closes that by walking the path one component at a
time.  Each component is opened relative to a descriptor for its parent, with
``O_NOFOLLOW`` among the flags, so the refusal is a property of the open
itself.  Nothing re-derives a path between the check and the use, because
there is no check -- the same reasoning that put ``O_NOFOLLOW`` on the blob
open in the first place, extended to the components above it.

The **root is opened normally**, deliberately.  Pointing a store's root
somewhere else -- ``.sdd/cas`` symlinked onto a larger volume -- is ordinary
operator configuration, and refusing it would break working installations to
defend against an attacker who, by definition, already controls the location
the operator chose.  Everything below the root is store-managed layout, where
a symlink is never something the store itself wrote.

The walk needs ``os.open`` to accept ``dir_fd`` **and** the platform to define
``O_NOFOLLOW``.  Windows has neither, so there it degrades to a single open of
the joined path -- today's behaviour, no worse -- rather than to a
``is_symlink()`` pre-check, which would trade an atomic guarantee for a race
window and call it an improvement.  Be precise about what that fallback is:
with ``O_NOFOLLOW`` undefined it refuses **nothing**, on the final component
or above it.  It is not a weaker guard; it is the absence of one, and a
Windows junction is followed there exactly as it was before.

Refusing symlinks is also not the whole of the problem it belongs to.  Nothing
about a link is required to plant a FIFO or a device at a name and stall the
reader that opens it, so ``require_regular_file`` covers that separately, by
opening non-blocking and rejecting the type on the descriptor.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
from typing import TYPE_CHECKING

from bernstein.core.security.path_containment import (
    MAX_SEGMENT_BYTES,
    PathContainmentError,
    contained_subpath,
    validate_relative_path,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = [
    "ANCHORED_OPEN_SUPPORTED",
    "CONTAINED_READ_SUPPORTED",
    "DEFAULT_MAX_CONTAINED_READ_BYTES",
    "MAX_CONTAINED_DEPTH",
    "MAX_CONTAINED_STEPS",
    "MAX_SYMLINK_HOPS",
    "ContainedDirectoryError",
    "ContainedEscapeError",
    "ContainedIrregularFileError",
    "ContainedMissingError",
    "ContainedOversizeError",
    "ContainedReadError",
    "ContainedReadUnsupportedError",
    "ContainedUnstableError",
    "open_anchored",
    "read_contained_regular_file",
]


# Both capabilities are required, not just ``dir_fd``: the anchored open
# refuses a symlink only because ``O_NOFOLLOW`` is among its flags, so
# selecting the walk on ``dir_fd`` alone would, on a platform offering one
# without the other, take the branch that cannot refuse anything.  This mirrors
# the reasoning in ``core.security.sigstore_attestation``.
ANCHORED_OPEN_SUPPORTED: bool = os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW")

#: True when this platform supports full descriptor-anchored traversal with
#: bounded within-root symlink resolution (``dir_fd`` on ``os.open`` and
#: ``os.readlink``, ``O_NOFOLLOW``, and ``O_DIRECTORY``). False on Windows.
CONTAINED_READ_SUPPORTED: bool = (
    ANCHORED_OPEN_SUPPORTED and hasattr(os, "O_DIRECTORY") and os.readlink in os.supports_dir_fd
)

#: Default byte ceiling for :func:`read_contained_regular_file` (64 MiB).
DEFAULT_MAX_CONTAINED_READ_BYTES: int = 64 * 1024 * 1024

#: Maximum symbolic-link resolutions permitted during one contained read.
MAX_SYMLINK_HOPS: int = 40

#: Maximum open directory descriptors simultaneously stacked during one contained read.
MAX_CONTAINED_DEPTH: int = 64

#: Maximum path-component walk steps permitted during one contained read.
MAX_CONTAINED_STEPS: int = 2048

_SPLIT_SEP_POSIX_RE = re.compile(r"/+")
_SPLIT_SEP_NT_RE = re.compile(r"[\\/]+")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _split_components(path_str: str) -> list[str]:
    pattern = _SPLIT_SEP_NT_RE if os.name == "nt" else _SPLIT_SEP_POSIX_RE
    return [c for c in pattern.split(path_str) if c not in ("", ".")]


def _is_absolute_target(link_target: str) -> bool:
    if os.name == "nt":
        return link_target[0] in "/\\" or bool(_WIN_DRIVE_RE.match(link_target))
    return link_target.startswith("/")


class ContainedReadError(Exception):
    """Base error for :func:`read_contained_regular_file`."""


class ContainedEscapeError(ContainedReadError, PathContainmentError):
    """Raised when a path, link target, root, or hardlink escapes containment."""


class ContainedMissingError(ContainedReadError):
    """Raised when the target or an ancestor directory does not exist."""


class ContainedIrregularFileError(ContainedReadError):
    """Raised when a path component is not the expected regular file/directory."""


class ContainedDirectoryError(ContainedIrregularFileError):
    """Raised when the final path names a directory rather than a regular file."""


class ContainedOversizeError(ContainedReadError):
    """Raised when the opened regular file exceeds ``max_bytes``."""


class ContainedUnstableError(ContainedReadError):
    """Raised when the opened file changes while its bytes are being read."""


class ContainedReadUnsupportedError(ContainedReadError):
    """Raised when ``strict_containment=True`` on a platform without ``dir_fd``."""


def _reject_irregular(fd: int, name: str) -> None:
    """Close *fd* and raise unless it is a regular file.

    A symlink refusal says nothing about what the open landed on when no link
    was involved at all.  A FIFO, device or directory planted at the name is a
    different way to reach the same end -- a reader that stalls or reads
    something that is not a stored blob -- so the type is checked on the
    descriptor already open, never by stat-ing the path again.
    """
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        os.close(fd)
        raise
    if not stat.S_ISREG(mode):
        os.close(fd)
        msg = f"not a regular file: {name!r}"
        raise OSError(errno.EINVAL, msg)


def open_anchored(
    root: Path,
    *components: str,
    flags: int,
    require_regular_file: bool = False,
) -> int:
    """Open ``root`` joined with *components*, refusing symlinked components.

    Args:
        root: Trusted anchor directory.  Opened without ``O_NOFOLLOW``: a
            symlinked root is operator configuration, not an attack.
        *components: Path components below *root*, outermost first.  Each is a
            single name; passing a separator, ``.`` or ``..`` is a programming
            error and is refused rather than resolved.
        flags: Open flags for the final component.  ``O_NOFOLLOW`` is added
            where the platform defines it; the caller supplies the rest
            (typically ``os.O_RDONLY``).
        require_regular_file: Refuse anything that is not a regular file.
            Adds ``O_NONBLOCK`` to the open so a FIFO cannot stall it, then
            rejects on the descriptor.  Stores that only ever write regular
            files should set this; it is off by default because a caller that
            legitimately opens a directory or device would otherwise break.

    Returns:
        An open file descriptor for the final component.  The caller owns it
        and must close it.

    Raises:
        ValueError: If no components are given, or one is not a single
            component name.
        OSError: As :func:`os.open` does.  Three errno values carry meaning for
            callers: ``ENOENT`` (``FileNotFoundError``) means a component is
            genuinely missing, ``ELOOP`` means one was a symlink and the open
            refused to follow it, and ``EINVAL`` means *require_regular_file*
            rejected the type.  Callers that treat a missing file as an
            ordinary miss must not widen that to ``OSError``, or a refused
            symlink would be reported as absence.
    """
    if not components:
        msg = "open_anchored requires at least one path component below the root"
        raise ValueError(msg)
    separators = tuple(sep for sep in (os.sep, os.altsep) if sep)
    for component in components:
        if component in {"", ".", ".."} or any(sep in component for sep in separators):
            msg = f"open_anchored components must be single names, got {component!r}"
            raise ValueError(msg)

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if require_regular_file:
        # ``O_NONBLOCK`` has to be on the open itself.  A FIFO planted at the
        # final component blocks *inside* ``os.open`` until a writer appears,
        # so an ``fstat`` afterwards would never be reached -- the check has to
        # be reachable before it can reject anything.  On a regular file the
        # flag changes nothing.
        flags |= getattr(os, "O_NONBLOCK", 0)

    if not ANCHORED_OPEN_SUPPORTED:
        # Windows and anything else missing either capability.  One open of the
        # joined path, with no symlink refusal anywhere: ``O_NOFOLLOW`` is not
        # defined here, so ``nofollow`` is 0 and this branch protects no
        # component, parent or final.  That is the behaviour that predates this
        # function, kept deliberately -- see the module docstring.
        fd = os.open(root.joinpath(*components), flags | nofollow)
        if require_regular_file:
            _reject_irregular(fd, components[-1])
        return fd

    directory_flag = getattr(os, "O_DIRECTORY", 0)
    parent_fd = os.open(root, os.O_RDONLY | directory_flag)
    try:
        for component in components[:-1]:
            # ``O_DIRECTORY`` makes a non-directory component fail as ENOTDIR
            # here rather than at the next open, so the errno names what is
            # actually wrong.  It is also why an intermediate component needs
            # no ``O_NONBLOCK``: a FIFO planted as a shard directory is
            # rejected on type before the blocking open handler ever runs, so
            # only the final component -- opened without ``O_DIRECTORY``,
            # because a blob is a file -- can stall.
            child_fd = os.open(
                component,
                os.O_RDONLY | nofollow | directory_flag,
                dir_fd=parent_fd,
            )
            # Move ownership to the child *before* closing the old descriptor.
            # Closing first and assigning after would, if that close raised,
            # leak the descriptor just opened and leave the cleanup below
            # closing one that already failed. Close errors on a read-only
            # directory descriptor carry no information a caller could act on
            # -- there is nothing buffered to lose -- so they are dropped
            # rather than aborting a walk that has otherwise succeeded.
            stale_fd, parent_fd = parent_fd, child_fd
            with contextlib.suppress(OSError):
                os.close(stale_fd)
        fd = os.open(components[-1], flags | nofollow, dir_fd=parent_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(parent_fd)
    if require_regular_file:
        _reject_irregular(fd, components[-1])
    return fd


def _valid_root_prefixes(root: Path, root_stat: os.stat_result) -> tuple[str, ...]:
    """Return path prefixes verified by ``(st_dev, st_ino)`` to name *root_stat*.

    Used only when expanding an absolute symlink inside *root*: if the target
    starts with a verified prefix, the prefix is stripped and the remainder is
    re-walked component-by-component from the already-open ``root_fd`` with
    ``O_NOFOLLOW``. A path string is never handed back to ``os.open``.
    """
    prefixes: list[str] = []
    for candidate in (os.path.realpath(root), os.path.abspath(root)):
        try:
            st = os.stat(candidate)
        except OSError:
            continue
        if (st.st_dev, st.st_ino) == (root_stat.st_dev, root_stat.st_ino):
            prefix = os.path.join(candidate, "")
            if prefix not in prefixes:
                prefixes.append(prefix)
    return tuple(prefixes)


def _expand_symlink_target(
    link_target: str,
    *,
    dir_fds: list[int],
    valid_prefixes: tuple[str, ...],
    relpath: str,
    label: str,
) -> list[str]:
    """Rewrite *link_target* into relative components walked from *dir_fds*."""
    if not link_target or "\x00" in link_target:
        msg = f"{label} {relpath!r} resolves outside its base directory"
        raise ContainedEscapeError(msg)
    strip_chars = "/\\" if os.name == "nt" else "/"
    if _is_absolute_target(link_target):
        normalized = link_target.rstrip(strip_chars)
        for prefix in valid_prefixes:
            root_without_sep = prefix.rstrip(strip_chars)
            if normalized == root_without_sep:
                while len(dir_fds) > 1:
                    with contextlib.suppress(OSError):
                        os.close(dir_fds.pop())
                return []
            if link_target.startswith(prefix):
                tail = link_target[len(prefix) :]
                while len(dir_fds) > 1:
                    with contextlib.suppress(OSError):
                        os.close(dir_fds.pop())
                return _split_components(tail)
        msg = f"{label} {relpath!r} resolves outside its base directory"
        raise ContainedEscapeError(msg)
    return _split_components(link_target)


def _clear_nonblock(fd: int) -> None:
    """Clear ``O_NONBLOCK`` once ``fstat`` has proven *fd* is a regular file."""
    nonblock = getattr(os, "O_NONBLOCK", 0)
    if not nonblock:
        return
    with contextlib.suppress(ImportError, OSError):
        import fcntl

        current = fcntl.fcntl(fd, fcntl.F_GETFL)
        if current & nonblock:
            fcntl.fcntl(fd, fcntl.F_SETFL, current & ~nonblock)


def _read_verified_regular_fd(
    fd: int,
    *,
    relpath: str,
    label: str,
    max_bytes: int,
    allow_hardlinks: bool,
    expected_dev: int | None,
    during_read: Callable[[], None] | None,
) -> bytes:
    """Validate *fd*, read at most *max_bytes*, and confirm inode stability.

    Note: the ``st_nlink > 1`` check is a best-effort heuristic (a concurrent
    unlink between ``open`` and ``fstat`` can drop ``nlink`` to 1 on platforms
    without ``protected_hardlinks``); ``expected_dev`` additionally refuses any
    cross-device mount/link when ``allow_hardlinks`` is ``False``.
    """
    try:
        st_before = os.fstat(fd)
        if stat.S_ISDIR(st_before.st_mode):
            msg = f"{label} {relpath!r} names a directory, not a regular file"
            raise ContainedDirectoryError(msg)
        if not stat.S_ISREG(st_before.st_mode):
            msg = f"{label} {relpath!r} is not a regular file"
            raise ContainedIrregularFileError(msg)
        if not allow_hardlinks:
            if expected_dev is not None and st_before.st_dev != expected_dev:
                msg = f"{label} {relpath!r} resolves outside its base directory (cross-device)"
                raise ContainedEscapeError(msg)
            if st_before.st_nlink > 1:
                msg = f"{label} {relpath!r} resolves outside its base directory (hardlink count {st_before.st_nlink})"
                raise ContainedEscapeError(msg)
        if st_before.st_size > max_bytes:
            msg = f"{label} {relpath!r} is {st_before.st_size} bytes, exceeding the {max_bytes}-byte limit"
            raise ContainedOversizeError(msg)

        _clear_nonblock(fd)
        chunks: list[bytes] = []
        total = 0
        hook_ran = False
        while True:
            step = min(65536, max_bytes + 1 - total)
            chunk = os.read(fd, max(1, step))
            if not hook_ran and during_read is not None:
                hook_ran = True
                during_read()
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                msg = f"{label} {relpath!r} exceeds the {max_bytes}-byte limit"
                raise ContainedOversizeError(msg)

        st_after = os.fstat(fd)
        if (
            total != st_before.st_size
            or st_after.st_size != st_before.st_size
            or st_after.st_mtime_ns != st_before.st_mtime_ns
            or st_after.st_ctime_ns != st_before.st_ctime_ns
        ):
            msg = f"{label} {relpath!r} changed while being read"
            raise ContainedUnstableError(msg)
        if not allow_hardlinks and st_after.st_nlink > 1:
            msg = f"{label} {relpath!r} resolves outside its base directory (hardlink count {st_after.st_nlink})"
            raise ContainedEscapeError(msg)
        return b"".join(chunks)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def read_contained_regular_file(
    root: Path,
    relpath: str,
    *,
    max_bytes: int = DEFAULT_MAX_CONTAINED_READ_BYTES,
    allow_within_root_symlinks: bool = True,
    allow_symlink_root: bool = False,
    allow_hardlinks: bool = False,
    strict_containment: bool = False,
    label: str = "path",
    _before_step: Callable[[int, str], None] | None = None,
    _during_read: Callable[[], None] | None = None,
) -> bytes:
    """Open and read *relpath* below *root* through anchored descriptors.

    On POSIX systems (:data:`CONTAINED_READ_SUPPORTED` is ``True``), *root* is
    anchored once as a directory descriptor (refusing a symlinked *root* unless
    *allow_symlink_root* is ``True``), and every path component is walked via
    ``dir_fd`` with ``O_NOFOLLOW``. When *allow_within_root_symlinks* is
    ``True``, symbolic links encountered along the walk are read via
    ``os.readlink(..., dir_fd=...)`` under a :data:`MAX_SYMLINK_HOPS` ceiling
    and re-walked through the same descriptor stack, refusing any ``..`` hop or
    absolute target that leaves *root*. The final file is opened non-blocking
    with ``O_NOFOLLOW``, verified on its descriptor to be a single-link regular
    file within *max_bytes*, read once, and re-checked via ``fstat`` so mid-read
    mutations fail closed instead of producing torn bytes.

    On platforms without ``dir_fd`` / ``O_NOFOLLOW`` (Windows), setting
    *strict_containment* raises :class:`ContainedReadUnsupportedError`. When
    *strict_containment* is ``False``, this falls back to
    :func:`~bernstein.core.security.path_containment.contained_subpath` plus
    descriptor type/size/stability checks; as documented in this module, that
    fallback cannot prevent a concurrent directory swap between resolution and
    open.
    """
    if max_bytes < 0:
        msg = f"max_bytes must be non-negative, got {max_bytes}"
        raise ValueError(msg)
    try:
        validate_relative_path(relpath, label=label)
    except PathContainmentError as exc:
        raise ContainedEscapeError(str(exc)) from exc

    if not CONTAINED_READ_SUPPORTED:
        if strict_containment:
            msg = f"descriptor-anchored containment for {label} is not supported on this platform"
            raise ContainedReadUnsupportedError(msg)
        if not root.exists():
            msg = f"{label} base directory does not exist"
            raise ContainedMissingError(msg)
        if not allow_symlink_root and root.is_symlink():
            msg = f"{label} {relpath!r} resolves outside its base directory"
            raise ContainedEscapeError(msg)
        if not root.is_dir():
            msg = f"{label} base path is not a directory"
            raise ContainedIrregularFileError(msg)
        try:
            resolved = contained_subpath(root, relpath, label=label)
        except PathContainmentError as exc:
            raise ContainedEscapeError(str(exc)) from exc
        if _before_step is not None:
            _before_step(0, resolved.name)
        open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(resolved, open_flags)
        except FileNotFoundError:
            msg = f"{label} {relpath!r} does not exist"
            raise ContainedMissingError(msg) from None
        except IsADirectoryError:
            msg = f"{label} {relpath!r} names a directory, not a regular file"
            raise ContainedDirectoryError(msg) from None
        except NotADirectoryError:
            msg = f"{label} {relpath!r} traverses a non-directory component"
            raise ContainedIrregularFileError(msg) from None
        except PermissionError:
            if resolved.is_dir():
                msg = f"{label} {relpath!r} names a directory, not a regular file"
                raise ContainedDirectoryError(msg) from None
            raise
        return _read_verified_regular_fd(
            fd,
            relpath=relpath,
            label=label,
            max_bytes=max_bytes,
            allow_hardlinks=allow_hardlinks,
            expected_dev=None,
            during_read=_during_read,
        )

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    noctty = getattr(os, "O_NOCTTY", 0)
    root_flags = os.O_RDONLY | directory_flag | (0 if allow_symlink_root else nofollow)
    try:
        root_fd = os.open(root, root_flags)
    except FileNotFoundError:
        msg = f"{label} base directory does not exist"
        raise ContainedMissingError(msg) from None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EFTYPE", -1), getattr(errno, "EMLINK", -1)):
            msg = f"{label} {relpath!r} resolves outside its base directory"
            raise ContainedEscapeError(msg) from None
        if exc.errno == errno.ENOTDIR:
            try:
                is_link = stat.S_ISLNK(os.lstat(root).st_mode)
            except OSError:
                is_link = False
            if is_link and not allow_symlink_root:
                msg = f"{label} {relpath!r} resolves outside its base directory"
                raise ContainedEscapeError(msg) from None
            msg = f"{label} base path is not a directory"
            raise ContainedIrregularFileError(msg) from None
        raise

    dir_fds: list[int] = [root_fd]
    try:
        root_stat = os.fstat(root_fd)
        valid_prefixes = _valid_root_prefixes(root, root_stat) if allow_within_root_symlinks else ()
        queue: list[str] = _split_components(relpath)
        hops = 0
        step_index = 0

        while queue:
            if step_index >= MAX_CONTAINED_STEPS:
                msg = f"{label} {relpath!r} exceeded {MAX_CONTAINED_STEPS} path-resolution steps"
                raise ContainedEscapeError(msg)
            if _before_step is not None:
                _before_step(step_index, queue[0])
            step_index += 1
            comp = queue.pop(0)
            if comp in ("", "."):
                continue
            if "\x00" in comp:
                msg = f"{label} {relpath!r} contains a NUL byte"
                raise ContainedEscapeError(msg)
            if comp == "..":
                if len(dir_fds) <= 1:
                    msg = f"{label} {relpath!r} resolves outside its base directory"
                    raise ContainedEscapeError(msg)
                with contextlib.suppress(OSError):
                    os.close(dir_fds.pop())
                continue
            encoded = len(comp.encode("utf-8", errors="surrogatepass"))
            if encoded > MAX_SEGMENT_BYTES:
                msg = f"{label} component exceeds the {MAX_SEGMENT_BYTES}-byte limit"
                raise ContainedEscapeError(msg)

            if queue:
                if len(dir_fds) >= MAX_CONTAINED_DEPTH:
                    msg = f"{label} {relpath!r} exceeded maximum directory depth ({MAX_CONTAINED_DEPTH})"
                    raise ContainedEscapeError(msg)
                try:
                    child_fd = os.open(
                        comp,
                        os.O_RDONLY | directory_flag | nofollow,
                        dir_fd=dir_fds[-1],
                    )
                    dir_fds.append(child_fd)
                    continue
                except FileNotFoundError:
                    msg = f"{label} {relpath!r} does not exist"
                    raise ContainedMissingError(msg) from None
                except OSError as exc:
                    if exc.errno not in (
                        errno.ELOOP,
                        errno.ENOTDIR,
                        getattr(errno, "EFTYPE", -1),
                        getattr(errno, "EMLINK", -1),
                    ):
                        raise
                    try:
                        link_target = os.readlink(comp, dir_fd=dir_fds[-1])
                    except FileNotFoundError:
                        msg = f"{label} {relpath!r} does not exist"
                        raise ContainedMissingError(msg) from None
                    except OSError as rl_exc:
                        if rl_exc.errno == errno.EINVAL:
                            msg = f"{label} {relpath!r} traverses a non-directory component {comp!r}"
                            raise ContainedIrregularFileError(msg) from None
                        raise
                    if not allow_within_root_symlinks:
                        msg = f"{label} {relpath!r} resolves outside its base directory"
                        raise ContainedEscapeError(msg) from None
                    hops += 1
                    if hops > MAX_SYMLINK_HOPS:
                        msg = f"{label} {relpath!r} exceeded {MAX_SYMLINK_HOPS} symbolic link hops"
                        raise ContainedEscapeError(msg) from None
                    expanded = _expand_symlink_target(
                        link_target,
                        dir_fds=dir_fds,
                        valid_prefixes=valid_prefixes,
                        relpath=relpath,
                        label=label,
                    )
                    queue = expanded + queue
                    continue

            try:
                file_fd = os.open(comp, os.O_RDONLY | nofollow | nonblock | noctty, dir_fd=dir_fds[-1])
            except FileNotFoundError:
                msg = f"{label} {relpath!r} does not exist"
                raise ContainedMissingError(msg) from None
            except IsADirectoryError:
                msg = f"{label} {relpath!r} names a directory, not a regular file"
                raise ContainedDirectoryError(msg) from None
            except OSError as exc:
                if exc.errno not in (
                    errno.ELOOP,
                    getattr(errno, "EFTYPE", -1),
                    getattr(errno, "EMLINK", -1),
                ):
                    raise
                try:
                    link_target = os.readlink(comp, dir_fd=dir_fds[-1])
                except FileNotFoundError:
                    msg = f"{label} {relpath!r} does not exist"
                    raise ContainedMissingError(msg) from None
                if not allow_within_root_symlinks:
                    msg = f"{label} {relpath!r} resolves outside its base directory"
                    raise ContainedEscapeError(msg) from None
                hops += 1
                if hops > MAX_SYMLINK_HOPS:
                    msg = f"{label} {relpath!r} exceeded {MAX_SYMLINK_HOPS} symbolic link hops"
                    raise ContainedEscapeError(msg) from None
                expanded = _expand_symlink_target(
                    link_target,
                    dir_fds=dir_fds,
                    valid_prefixes=valid_prefixes,
                    relpath=relpath,
                    label=label,
                )
                if not expanded:
                    msg = f"{label} {relpath!r} names a directory, not a regular file"
                    raise ContainedDirectoryError(msg) from None
                queue = expanded
                continue

            return _read_verified_regular_fd(
                file_fd,
                relpath=relpath,
                label=label,
                max_bytes=max_bytes,
                allow_hardlinks=allow_hardlinks,
                expected_dev=root_stat.st_dev,
                during_read=_during_read,
            )

        msg = f"{label} {relpath!r} names a directory, not a regular file"
        raise ContainedDirectoryError(msg)
    finally:
        while dir_fds:
            with contextlib.suppress(OSError):
                os.close(dir_fds.pop())
