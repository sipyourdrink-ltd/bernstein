"""JSON-RPC 2.0 + A2A projection helpers for the inbound server surface (#2609).

The binding design directive fixes the wire binding as JSON-RPC 2.0 (with SSE
for ``message/stream``). This module holds the framework-agnostic core so the
FastAPI route in :mod:`bernstein.core.routes.a2a_jsonrpc` is a thin adapter:

* request parsing and the ``result`` / ``error`` envelopes (JSON-RPC 2.0);
* extracting the caller's text from an A2A ``Message``;
* projecting a Bernstein task's status onto an A2A ``Task`` state; and
* building the completed-task ``Artifact`` whose ``Part`` list carries a
  lineage-receipt reference plus the exact payload that receipt attests.

The last point is the callable-node's whole reason for existing: a peer that
cannot take streaming or artifacts still reaches the same completed ``Task``
by polling ``tasks/get``, and the ``Artifact`` it receives contains both the
receipt and the bytes the receipt covers, so it verifies the answer offline.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

__all__ = [
    "JSONRPC_INTERNAL_ERROR",
    "JSONRPC_INVALID_PARAMS",
    "JSONRPC_INVALID_REQUEST",
    "JSONRPC_METHOD_NOT_FOUND",
    "JSONRPC_PARSE_ERROR",
    "JSONRPCError",
    "JSONRPCRequest",
    "a2a_state_for_bernstein",
    "build_completed_artifact",
    "build_task_object",
    "extract_message_text",
    "jsonrpc_error_response",
    "jsonrpc_result_response",
    "negotiated_version",
    "normalize_v1_params",
    "parse_jsonrpc_request",
    "task_v1",
    "validate_v1_params",
]

# JSON-RPC 2.0 reserved error codes (§5.1).
JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603


class JSONRPCError(Exception):
    """A JSON-RPC error to project into an ``error`` envelope.

    Attributes:
        code: JSON-RPC error code.
        message: Human-readable summary.
        data: Optional structured detail.
    """

    def __init__(self, code: int, message: str, *, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass(frozen=True, slots=True)
class JSONRPCRequest:
    """A parsed, validated JSON-RPC 2.0 request object.

    Attributes:
        id: The request id echoed on the response. May be ``None`` for
            notifications, though the A2A methods here always carry one.
        method: The invoked method name (e.g. ``message/send``).
        params: The params object (always a dict; positional params are
            rejected because every A2A method takes named params).
    """

    id: Any
    method: str
    params: dict[str, Any]


def parse_jsonrpc_request(body: Any) -> JSONRPCRequest:
    """Validate a decoded JSON body as a JSON-RPC 2.0 request.

    Args:
        body: The already-JSON-decoded request body.

    Returns:
        A :class:`JSONRPCRequest`.

    Raises:
        JSONRPCError: With :data:`JSONRPC_INVALID_REQUEST` when the body is not
            a conformant request object.
    """
    if not isinstance(body, dict):
        raise JSONRPCError(JSONRPC_INVALID_REQUEST, "request must be a JSON object")
    if body.get("jsonrpc") != "2.0":
        raise JSONRPCError(JSONRPC_INVALID_REQUEST, "jsonrpc version must be exactly '2.0'")
    method = body.get("method")
    if not isinstance(method, str) or not method:
        raise JSONRPCError(JSONRPC_INVALID_REQUEST, "method must be a non-empty string")
    params = body.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        # A2A methods all take named params; positional lists are refused so a
        # malformed call fails at the boundary rather than deep in a handler.
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "params must be an object")
    return JSONRPCRequest(id=body.get("id"), method=method, params=params)


def jsonrpc_result_response(request_id: Any, result: Any) -> dict[str, Any]:
    """Return a JSON-RPC 2.0 success envelope."""
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def jsonrpc_error_response(request_id: Any, code: int, message: str, *, data: Any = None) -> dict[str, Any]:
    """Return a JSON-RPC 2.0 error envelope."""
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


# ---------------------------------------------------------------------------
# A2A message extraction
# ---------------------------------------------------------------------------


def extract_message_text(params: dict[str, Any]) -> str:
    """Return the concatenated text of an A2A ``message/send`` message.

    A2A messages carry a ``parts`` array; this joins every ``text`` part in
    order and ignores non-text parts (file / data). An empty result is a
    protocol error - there is nothing to act on.

    Raises:
        JSONRPCError: :data:`JSONRPC_INVALID_PARAMS` when no message or no
            usable text is present.
    """
    message = params.get("message")
    if not isinstance(message, dict):
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "params.message is required")
    parts = message.get("parts")
    if not isinstance(parts, list):
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "params.message.parts must be an array")
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, dict) and part.get("kind") == "text":
            text = part.get("text")
            if isinstance(text, str):
                chunks.append(text)
    joined = "".join(chunks)
    if not joined.strip():
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "message carries no text part")
    return joined


# ---------------------------------------------------------------------------
# A2A task projection
# ---------------------------------------------------------------------------

#: Bernstein task status -> A2A task state. Mirrors ``_BERNSTEIN_TO_A2A`` in
#: :mod:`bernstein.core.protocols.a2a.a2a` but yields the A2A *string* the wire
#: expects, and covers the states an inbound task can reach.
_BERNSTEIN_TO_A2A_STATE: dict[str, str] = {
    "planned": "submitted",
    "open": "submitted",
    "claimed": "working",
    "in_progress": "working",
    "waiting_for_subtasks": "working",
    "blocked": "input-required",
    "blocked_by_abandon": "input-required",
    "pending_approval": "input-required",
    "suspended": "input-required",
    "done": "completed",
    "closed": "completed",
    "failed": "failed",
    "refused": "failed",
    "abandoned": "failed",
    "orphaned": "failed",
    "cancelled": "canceled",
}


def a2a_state_for_bernstein(status: str) -> str:
    """Return the A2A task-state string for a Bernstein task status.

    Unknown statuses degrade to ``submitted`` rather than raising: a caller
    polling ``tasks/get`` should keep polling, not receive a terminal error
    for a status this projection has not enumerated.
    """
    return _BERNSTEIN_TO_A2A_STATE.get(status, "submitted")


def build_task_object(
    *,
    task_id: str,
    context_id: str,
    state: str,
    timestamp: str,
    artifacts: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an A2A ``Task`` object for a JSON-RPC result.

    Args:
        task_id: The A2A task id (echoed to the caller for ``tasks/get``).
        context_id: The A2A context id grouping related tasks.
        state: A2A task state string (see :func:`a2a_state_for_bernstein`).
        timestamp: ISO-8601 status timestamp.
        artifacts: Completed-task artifacts, when any.
        metadata: Free-form metadata (used to carry the acceptance receipt).
    """
    task: dict[str, Any] = {
        "id": task_id,
        "contextId": context_id,
        "kind": "task",
        "status": {"state": state, "timestamp": timestamp},
        "artifacts": artifacts or [],
        "history": [],
    }
    if metadata:
        task["metadata"] = metadata
    return task


def attested_completion_payload(*, task_id: str, result: str) -> dict[str, Any]:
    """Return the exact object a completion receipt attests to.

    Kept tiny and explicit so a peer reconstructs it byte-for-byte from the
    artifact and verifies the receipt offline: it is the ``content_hash``
    pre-image, nothing more.
    """
    return {"taskId": task_id, "result": result}


def build_completed_artifact(
    *,
    task_id: str,
    result: str,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    """Build the completed-task ``Artifact`` carrying a receipt reference.

    The artifact has two parts:

    * a ``text`` part with the human-readable result, for any client; and
    * a ``data`` part carrying ``{attested, lineageReceipt}`` - the payload
      the receipt covers and the receipt itself - so a client that cannot take
      artifacts still gets everything it needs to verify the answer offline via
      ``bernstein a2a verify``.
    """
    return {
        "artifactId": f"{task_id}-result",
        "name": "result",
        "parts": [
            {"kind": "text", "text": result},
            {
                "kind": "data",
                "data": {
                    "attested": attested_completion_payload(task_id=task_id, result=result),
                    "lineageReceipt": receipt,
                },
            },
        ],
    }


def negotiated_version(value: str | None) -> str:
    """Select the wire contract; absent versions retain A2A 0.3 semantics."""
    value = (value or "").strip()
    if not value:
        return "0.3"
    if re.fullmatch(r"\d+\.\d+(?:\.\d+)?", value):
        version = ".".join(value.split(".")[:2])
        if version in {"0.3", "1.0"}:
            return version
    raise JSONRPCError(-32009, "Unsupported A2A version; supported versions are 1.0 and 0.3")


def normalize_v1_params(params: dict[str, Any]) -> dict[str, Any]:
    """Treat ProtoJSON null fields as unset without altering arbitrary metadata."""
    result = {key: value for key, value in params.items() if value is not None}
    for key in ("message", "configuration"):
        if isinstance(result.get(key), dict):
            result[key] = {name: value for name, value in result[key].items() if value is not None}
    message = result.get("message")
    if isinstance(message, dict) and isinstance(message.get("parts"), list):
        message["parts"] = [
            {key: value for key, value in part.items() if value is not None or key == "data"}
            if isinstance(part, dict)
            else part
            for part in message["parts"]
        ]
    if isinstance(message, dict) and type(message.get("role")) in (int, float):
        message["role"] = {1: "ROLE_USER", 2: "ROLE_AGENT"}.get(message["role"], message["role"])
    states = (
        "UNSPECIFIED",
        "SUBMITTED",
        "WORKING",
        "COMPLETED",
        "FAILED",
        "CANCELED",
        "INPUT_REQUIRED",
        "REJECTED",
        "AUTH_REQUIRED",
    )
    status = result.get("status")
    if type(status) in (int, float) and status in range(len(states)):
        result["status"] = "TASK_STATE_" + states[int(status)]
    for container in (result, result.get("configuration", {})):
        if not isinstance(container, dict):
            continue
        for key in ("historyLength", "pageSize"):
            value = container.get(key)
            if (isinstance(value, str) and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value)) or type(
                value
            ) is float:
                try:
                    number = Decimal(str(value))
                    if number.is_finite() and -(2**31) <= number <= 2**31 - 1 and number == number.to_integral_value():
                        container[key] = int(number)
                except (InvalidOperation, ValueError, OverflowError):
                    pass  # The validator rejects values outside the int32 contract.
    return result


def validate_v1_params(method: str, params: dict[str, Any]) -> None:
    """Validate the supported A2A 1.0 inputs before any task is created."""
    for key in ("tenant", "id", "contextId", "pageToken", "statusTimestampAfter"):
        if key in params and not isinstance(params[key], str):
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, f"{key} must be a string")
    for key in ("metadata", "configuration"):
        if key in params and not isinstance(params[key], dict):
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, f"{key} must be an object")
    history = params.get("historyLength")
    if history is not None and (type(history) is not int or not 0 <= history <= 2**31 - 1):
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "historyLength must be a non-negative int32")
    if method in {"GetTask", "CancelTask"} and not params.get("id"):
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "id is required")
    if method == "ListTasks":
        page_size = params.get("pageSize", 50)
        if type(page_size) is not int or not 1 <= page_size <= 100:
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, "pageSize must be an integer from 1 to 100")
        if "includeArtifacts" in params and type(params["includeArtifacts"]) is not bool:
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, "includeArtifacts must be a boolean")
        states = {f"TASK_STATE_{state.upper().replace('-', '_')}" for state in _BERNSTEIN_TO_A2A_STATE.values()}
        states.update({"TASK_STATE_UNSPECIFIED", "TASK_STATE_REJECTED", "TASK_STATE_AUTH_REQUIRED"})
        if "status" in params and (not isinstance(params["status"], str) or params["status"] not in states):
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, "status must be an A2A 1.0 TaskState")
    if method != "SendMessage":
        return
    message = params.get("message")
    if not isinstance(message, dict):
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "message is required")
    if not isinstance(message.get("messageId"), str) or not message["messageId"]:
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "message.messageId is required")
    if message.get("role") not in ("ROLE_USER", "ROLE_AGENT"):
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "message.role must be ROLE_USER or ROLE_AGENT")
    for key in ("taskId", "contextId"):
        if key in message and not isinstance(message[key], str):
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, f"message.{key} must be a string")
    if "metadata" in message and not isinstance(message["metadata"], dict):
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "message.metadata must be an object")
    for key in ("extensions", "referenceTaskIds"):
        if key in message and (
            not isinstance(message[key], list) or any(not isinstance(value, str) for value in message[key])
        ):
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, f"message.{key} must be an array of strings")
    if message.get("referenceTaskIds"):
        raise JSONRPCError(-32004, "referenceTaskIds are not supported by this task adapter")
    parts = message.get("parts")
    if not isinstance(parts, list) or not parts:
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "message.parts must be a non-empty array")
    for part in parts:
        if (
            not isinstance(part, dict)
            or sum(key in part for key in ("text", "raw", "url", "data")) != 1
            or "kind" in part
        ):
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, "each part must contain exactly one A2A 1.0 content field")
        if "text" not in part or part.get("mediaType", "text/plain") != "text/plain":
            raise JSONRPCError(-32005, "this agent accepts text/plain message parts")
        if not isinstance(part["text"], str):
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, "part.text must be a string")
        if "metadata" in part and not isinstance(part["metadata"], dict):
            raise JSONRPCError(JSONRPC_INVALID_PARAMS, "part.metadata must be an object")
    config = params.get("configuration", {})
    validate_v1_params("Configuration", config)
    if "returnImmediately" in config and type(config["returnImmediately"]) is not bool:
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "returnImmediately must be a boolean")
    if "taskPushNotificationConfig" in config:
        raise JSONRPCError(-32003, "push notifications are not supported")
    modes = config.get("acceptedOutputModes", [])
    if not isinstance(modes, list) or any(not isinstance(mode, str) for mode in modes):
        raise JSONRPCError(JSONRPC_INVALID_PARAMS, "acceptedOutputModes must be an array of media types")
    if modes and not any(mode in {"text/plain", "application/json", "*/*"} for mode in modes):
        raise JSONRPCError(-32005, "supported output modes are text/plain and application/json")


def task_v1(task: dict[str, Any], *, history_length: int | None = None) -> dict[str, Any]:
    """Project the existing task/receipt payload into normative A2A ProtoJSON."""
    result = copy.deepcopy(task)
    result.pop("kind", None)
    result["status"]["state"] = "TASK_STATE_" + result["status"]["state"].upper().replace("-", "_")
    timestamp = result["status"].get("timestamp")
    if isinstance(timestamp, str):
        result["status"]["timestamp"] = (
            datetime.fromisoformat(timestamp).astimezone(UTC).isoformat().replace("+00:00", "Z")
        )
    for artifact in result.get("artifacts", []):
        for part in artifact.get("parts", []):
            part.pop("kind", None)
    if history_length == 0:
        result.pop("history", None)
    return result
