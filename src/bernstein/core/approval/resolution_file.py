"""Authenticated resolution files for the tool-call approval queue.

The queue publishes each decision as ``<id>.resolved.json`` so that a waiter
in another process can act on it. That directory is inside the project, where
agents can write, so the file's content alone says nothing about who decided.

The mechanism is the one the task approval gates use
(:mod:`bernstein.core.security.approval_decision`): an HMAC-SHA256 over the
canonical record, under a key derived for this purpose from the install's
audit master key, which lives outside the project. The MAC covers every field
of the record, with the tool arguments replaced by their digest and the
request nonce by its digest. A record therefore counts only for the call and
the request it was made for.

As there, a process running as the same OS user can read the audit key and so
can sign a record deliberately. The MAC stops writes that merely create, edit
or copy a file.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import TYPE_CHECKING, Any, Final, cast

from bernstein.core.approval.models import (
    ApprovalDecision,
    ApprovalPrincipal,
    PendingApproval,
    ResolvedApproval,
)
from bernstein.core.security.approval_decision import NotRegularFileError, read_regular_file
from bernstein.core.security.key_derivation import (
    DOMAIN_TOOL_APPROVAL_DECISION,
    derive_store_key,
    domain_tag,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

#: Schema marker embedded in every signed record.
RESOLUTION_SCHEMA: Final[str] = "bernstein.tool-approval-decision/v1"

#: Upper bound on a queue file a reader is willing to parse. It holds the tool
#: arguments, which can include the whole content of a written file.
MAX_FILE_BYTES: Final[int] = 64 * 1024 * 1024


class UnverifiedResolutionError(ValueError):
    """The content of a resolution slot is not an authentic decision."""


class VerificationKeyUnavailableError(UnverifiedResolutionError):
    """There is no key to check a resolution with, so it may be authentic."""


def argument_digest(tool_args: Any) -> str:
    """Return the SHA-256 of the canonical encoding of *tool_args*.

    ASCII escapes preserve every string accepted by the queue's JSON reader,
    including legacy unpaired surrogates.
    """
    encoded = json.dumps(tool_args, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def signing_key() -> bytes:
    """Return the key that signs resolutions, creating the master key if absent.

    Raises:
        RuntimeError: When the master key is empty, or its file is not private.
    """
    from bernstein.core.security.audit import load_or_create_audit_key

    master = load_or_create_audit_key()
    if not master:
        raise RuntimeError("the audit key file is empty")
    return derive_store_key(master, DOMAIN_TOOL_APPROVAL_DECISION)


def verification_key() -> bytes | None:
    """Return the key that verifies resolutions, or ``None`` if it is unavailable.

    Never creates a master key: under a new one no existing record verifies.
    """
    from bernstein.core.security.audit import load_audit_key

    try:
        master = load_audit_key()
    except (OSError, RuntimeError):
        return None
    return derive_store_key(master, DOMAIN_TOOL_APPROVAL_DECISION) if master else None


def _nonce_digest(pending: PendingApproval) -> str:
    """Return the form of the request nonce a record carries.

    The nonce itself stays out of the file.
    """
    return hashlib.sha256(pending.nonce).hexdigest()


def _mac(key: bytes, record: Mapping[str, Any]) -> str:
    """Return the MAC over every field of *record* except ``mac`` itself."""
    signed = {name: value for name, value in record.items() if name not in ("mac", "tool_args")}
    signed["tool_args_sha256"] = argument_digest(record["tool_args"])
    body = json.dumps(signed, sort_keys=True, separators=(",", ":"), allow_nan=False)
    message = f"{domain_tag(DOMAIN_TOOL_APPROVAL_DECISION)}\n{body}".encode("ascii")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def build_resolution_record(
    resolution: ResolvedApproval,
    pending: PendingApproval,
    *,
    resolution_id: str,
) -> dict[str, Any]:
    """Return the record of *resolution* of *pending*, not signed yet.

    It proves nothing until :func:`sign_resolution_record` completes it, which
    must wait for the audit entry.
    """
    record = resolution.to_dict()
    record.update(
        schema=RESOLUTION_SCHEMA,
        resolution_id=resolution_id,
        tool_name=pending.tool_name,
        tool_args=pending.tool_args,
        nonce_sha256=_nonce_digest(pending),
    )
    return record


def sign_resolution_record(record: Mapping[str, Any], key: bytes) -> dict[str, Any]:
    """Return *record* with its MAC under *key*."""
    return {**record, "mac": _mac(key, record)}


def read_resolution_file(path: Path) -> bytes:
    """Return the content of the resolution slot *path*.

    Raises:
        FileNotFoundError: When the slot is empty.
        OSError: When the slot cannot be read, so its content is unknown.
        UnverifiedResolutionError: When it holds something no resolver writes.
    """
    try:
        content = read_regular_file(path, max_bytes=MAX_FILE_BYTES)
    except NotRegularFileError as exc:
        raise UnverifiedResolutionError("not a regular file") from exc
    if len(content) > MAX_FILE_BYTES:
        raise UnverifiedResolutionError("too large")
    return content


def verify_resolution(
    content: bytes,
    approval_id: str,
    *,
    pending: PendingApproval | None,
    key: bytes | None,
) -> ResolvedApproval:
    """Return the decision on *approval_id* that *content* proves.

    Args:
        content: What the resolution slot holds.
        approval_id: The id the slot belongs to.
        pending: The open request, when the caller has it. The record must
            then carry its nonce, tool name and arguments.
        key: The result of :func:`verification_key`.

    Raises:
        VerificationKeyUnavailableError: When *key* is ``None``.
        UnverifiedResolutionError: For anything else but an authentic decision
            on this approval. No other exception escapes, whatever the content.
    """
    if key is None:
        raise VerificationKeyUnavailableError(
            "no usable audit key was found. If the key was moved with BERNSTEIN_AUDIT_KEY_PATH or "
            "XDG_STATE_HOME, this process needs the same setting"
        )
    try:
        return _verify(content, approval_id, pending, key)
    except UnverifiedResolutionError:
        raise
    except Exception as exc:
        raise UnverifiedResolutionError("not a usable record") from exc


def _verify(content: bytes, approval_id: str, pending: PendingApproval | None, key: bytes) -> ResolvedApproval:
    decoded: Any = json.loads(content)
    if not isinstance(decoded, dict):
        raise UnverifiedResolutionError("not a JSON object")
    record = cast("dict[str, Any]", decoded)
    mac = record.get("mac")
    if not isinstance(mac, str) or record.get("schema") != RESOLUTION_SCHEMA:
        raise UnverifiedResolutionError("not signed")
    if not hmac.compare_digest(mac.encode("utf-8"), _mac(key, record).encode("ascii")):
        raise UnverifiedResolutionError(
            "bad signature. The file was altered, or signed with another audit key: check that "
            "BERNSTEIN_AUDIT_KEY_PATH and XDG_STATE_HOME are the same for both processes"
        )
    if record["approval_id"] != approval_id:
        raise UnverifiedResolutionError("it belongs to another approval")
    if pending is not None:
        if not hmac.compare_digest(str(record["nonce_sha256"]), _nonce_digest(pending)):
            raise UnverifiedResolutionError("it answers another request")
        if record["tool_name"] != pending.tool_name or argument_digest(record["tool_args"]) != argument_digest(
            pending.tool_args
        ):
            raise UnverifiedResolutionError("it describes another tool call")
    return ResolvedApproval(
        approval_id=approval_id,
        decision=ApprovalDecision(record["decision"]),
        principal=ApprovalPrincipal.from_dict(record["principal"]),
        reason=record["reason"],
        resolved_at=float(record["resolved_at"]),
    )
