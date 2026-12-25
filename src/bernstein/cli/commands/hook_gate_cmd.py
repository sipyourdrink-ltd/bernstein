"""``bernstein hook-gate``: in-process verification gate for worker hooks (#2360).

A gate-capable adapter wires its worker's PreToolUse and Stop hooks to
``bernstein hook-gate check``. The command reads the hook event JSON on stdin,
loads the task's persisted policy, and enforces it in-session:

* **PreToolUse** -- an out-of-scope write (a Write/Edit target outside the
  task's path allowlist) is refused; the refusal is sealed as a gate receipt
  and the command exits ``2`` so the tool call never runs.
* **Stop** -- the task's required verification producers run in-session; the
  attempt is sealed as a proof-of-done receipt and the command exits ``2`` when
  a required check failed, so the worker cannot end its turn on red.

The receipt IS an evidence bundle (issue #2362), anchored in the HMAC audit
chain, so a downstream verifier cannot tell from the schema whether the gate
fired here or scheduler-side. The scheduler-side gate stays authoritative and
runs regardless; the in-process gate is defence in depth. Enforcement is
fail-open on unexpected errors -- a bug in sealing must never wedge a worker --
but a computed block is always emitted, and waits only a limited time for its
receipt.

    bernstein hook-gate check --session <id> --event PreToolUse
    bernstein hook-gate check --session <id> --event Stop
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from concurrent.futures import Future
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Callable

    from bernstein.core.security.hook_gate import GateOutcome

logger = logging.getLogger(__name__)

_ALLOW = 0
_BLOCK = 2

#: Name of the threads that record a decision.
_RECORD_THREAD = "hook-gate-record"


@click.group("hook-gate")
def hook_gate_group() -> None:
    """In-process verification gate driven by worker hooks.

    \b
      bernstein hook-gate check --session <id> --event PreToolUse
      bernstein hook-gate check --session <id> --event Stop
    """


@hook_gate_group.command("check")
@click.option("--session", "session_id", required=True, help="Worker session id (policy key).")
@click.option(
    "--event",
    "event",
    required=True,
    type=click.Choice(["PreToolUse", "Stop"]),
    help="Hook event to evaluate.",
)
@click.option(
    "--workdir",
    "-w",
    type=click.Path(file_okay=False),
    default=".",
    show_default=True,
    help="Worktree root containing .sdd/ (defaults to the hook's cwd).",
)
@click.option(
    "--timestamp",
    type=int,
    default=None,
    help="Override the receipt seal timestamp (deterministic replay/tests).",
)
@click.option(
    "--role",
    "role",
    default="worker",
    show_default=True,
    help="Agent role recorded on a pending approval (#4543).",
)
@click.option("--rules", "rules_token", default=None, help="Permission rules as they were when the agent started.")
@click.option("--operator-root", default=None, help="Project root that the rules and approvals belong to.")
def hook_gate_check_cmd(
    session_id: str,
    event: str,
    workdir: str,
    timestamp: int | None,
    role: str,
    rules_token: str | None,
    operator_root: str | None,
) -> None:
    """Evaluate one hook event in-session and block or allow.

    Reads the hook event JSON on stdin. Exits 2 to block (refuse the tool call
    or refuse to end the turn), 0 to allow. A missing or unreadable policy, an
    unsafe session id, or an unexpected error degrades to allow-through so the
    authoritative scheduler-side gate stays the sole enforcement point.
    """
    from bernstein.core.security.hook_gate import (
        evaluate_completion_gate,
        evaluate_path_gate,
        read_policy,
        seal_gate_receipt,
    )
    from bernstein.core.server.hooks_receiver import InvalidSessionIdError, validate_session_id

    root = Path(workdir)

    # permission_rules come first and, unlike the rest of this command, refuse
    # on any failure. A call they let through still meets the path policy.
    payload: dict[str, object] | None = None
    operator_approved = False
    if rules_token is not None and event == "PreToolUse":
        payload = _read_stdin_json()
        operator_approved = _enforce_permission_rules(
            rules_token,
            payload,
            session_id=session_id,
            agent_role=role,
            worktree=root,
            operator_root=Path(operator_root) if operator_root else root,
        )

    # An unsafe session id must never reach the filesystem; degrade to allow.
    try:
        validate_session_id(session_id)
    except InvalidSessionIdError:
        logger.warning("hook-gate: rejected unsafe session id; allowing through")
        raise SystemExit(_ALLOW) from None

    policy = read_policy(root, session_id)
    policy_active = policy is not None and policy.is_active
    # Assigned in both branches; the PreToolUse arm may legitimately be None
    # when no path policy is active and only the approval gate ran.
    outcome: GateOutcome | None

    if event == "Stop":
        # AC4: no policy -> degrade to the scheduler-side gate, no weakening.
        if not policy_active or policy is None:
            raise SystemExit(_ALLOW)
        _read_stdin_json()
        ts = timestamp if timestamp is not None else int(_now())
        outcome = evaluate_completion_gate(policy, workdir=root)
        receipt_task_id = f"{policy.task_id}#gate:completion:{ts}"
    else:  # PreToolUse
        if rules_token is not None:
            from bernstein.core.security.hook_gate import EDIT_TOOL_NAMES

            # This hook sees every tool for the rules' sake. The path policy and
            # the approval queue keep their scope: write tools of a task that
            # has a policy.
            if not policy_active or payload is None or payload.get("tool_name") not in EDIT_TOOL_NAMES:
                raise SystemExit(_ALLOW)
        payload = _read_stdin_json() if payload is None else payload
        ts = timestamp if timestamp is not None else int(_now())
        tool_name = str(payload.get("tool_name", ""))
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = {}

        # The path policy runs first when one is active: an out-of-scope write
        # is refused deterministically, never put to an operator.
        gate_input = tool_input if rules_token is None else _from_call_directory(payload, tool_input)
        outcome = (
            evaluate_path_gate(policy, tool_name=tool_name, tool_input=gate_input, workdir=root)
            if policy_active and policy is not None
            else None
        )
        if outcome is None or not outcome.blocked:
            # #4543 - the interactive approval gate. Deliberately NOT behind
            # `policy_active`: the path policy and the approval queue are
            # independent mechanisms, and a session with no owned_files still
            # gets approvals. `gate_tool_call` is itself a no-op unless the
            # operator turned approvals on, so the default profile is unchanged.
            if operator_approved:
                raise SystemExit(_ALLOW)
            _enforce_approval_gate(
                session_id=session_id,
                agent_role=role,
                tool_name=tool_name,
                tool_args=tool_input,
                workdir=root,
            )
            raise SystemExit(_ALLOW)
        assert policy is not None  # outcome.blocked implies policy_active
        receipt_task_id = f"{policy.task_id}#gate:pretooluse:{ts}"

    # Seal the receipt (fail-open on seal errors: the decision still stands).
    sealed_task_id = ""
    try:
        _record_within_limit(
            partial(
                seal_gate_receipt,
                workdir=root,
                task_id=receipt_task_id,
                outcomes=outcome.outcomes,
                timestamp=ts,
            )
        )
        sealed_task_id = receipt_task_id
    except Exception as exc:  # sealing must never wedge the worker
        # Credential-adjacent path (touches the audit HMAC key): log the
        # exception type only, never its text.
        logger.warning("hook-gate: receipt seal skipped, exception type %s", type(exc).__name__)

    # Stream the decision into the JSONL sidecar the orchestrator ingests,
    # linked to the receipt it sealed (event-to-receipt mapping in ingestion),
    # or to none when the seal failed or did not finish in time.
    try:
        from bernstein.core.server.hooks_receiver import write_gate_decision_event

        _record_within_limit(
            partial(
                write_gate_decision_event,
                session_id,
                root,
                gate_event=outcome.event,
                blocked=outcome.blocked,
                reason=outcome.reason,
                receipt_task_id=sealed_task_id,
            )
        )
    except Exception as exc:  # observability must never wedge the worker
        logger.debug("hook-gate: gate decision sidecar skipped, exception type %s", type(exc).__name__)

    if outcome.blocked:
        # stderr is fed back to the model; exit 2 refuses the action.
        click.echo(outcome.reason or "hook-gate: blocked", err=True)
        raise SystemExit(_BLOCK)
    raise SystemExit(_ALLOW)


def _record_within_limit(write: Callable[[], object]) -> None:
    """Run *write*, but stop waiting for it after ``SETTLE_LIMIT_SECONDS``.

    Another process can hold a lock that the write needs, and the agent runtime
    drops a hook that takes too long together with its decision. A daemon
    thread waits instead, so that the exit of this process does not.

    Raises:
        TimeoutError: When the limit passes first.
    """
    from bernstein.core.approval.config import SETTLE_LIMIT_SECONDS

    outcome: Future[None] = Future()

    def run() -> None:
        try:
            write()
        except BaseException as exc:
            outcome.set_exception(exc)
        else:
            outcome.set_result(None)

    threading.Thread(target=run, name=_RECORD_THREAD, daemon=True).start()
    outcome.result(timeout=SETTLE_LIMIT_SECONDS)


def _call_directory(payload: dict[str, object], worktree: Path) -> Path:
    """Return the directory relative operands of this call are resolved against."""
    cwd = payload.get("cwd")
    return Path(cwd) if isinstance(cwd, str) and Path(cwd).is_absolute() else worktree.resolve()


def _from_call_directory(payload: dict[str, object], tool_input: dict[str, object]) -> dict[str, object]:
    """Make relative file paths absolute against the call's own directory."""
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return tool_input
    resolved = dict(tool_input)
    for key in ("file_path", "notebook_path", "path", "filePath"):
        value = resolved.get(key)
        if isinstance(value, str) and value:
            resolved[key] = str(Path(cwd) / value)
    return resolved


def _enforce_permission_rules(
    rules_token: str,
    payload: dict[str, object],
    *,
    session_id: str,
    agent_role: str,
    worktree: Path,
    operator_root: Path,
) -> bool:
    """Apply ``permission_rules:`` to one tool call, refusing on any failure.

    Returns ``True`` when an ``ask`` rule matched and the approval gate let the
    call through, ``False`` when no rule stands in the way. Every other outcome
    exits with the blocking code.
    """
    try:
        from dataclasses import replace

        from bernstein.core.security.permission_rules import RuleAction, decode_rules, match_tool_call

        tool_name = payload.get("tool_name")
        tool_input = payload.get("tool_input")
        if not isinstance(tool_name, str) or not tool_name or not isinstance(tool_input, dict):
            raise ValueError("the hook event does not describe a tool call")
        args = dict(tool_input)
        match = match_tool_call(
            decode_rules(rules_token),
            tool_name,
            args,
            trees=(worktree.resolve(), operator_root),
            cwd=_call_directory(payload, worktree),
        )
        if match.action is None or match.action is RuleAction.ALLOW:
            return False
        if match.action is RuleAction.DENY:
            click.echo(f"{match.reason} (rule '{match.rule_id}' denies this {tool_name} call)", err=True)
            raise SystemExit(_BLOCK)

        from bernstein.core.approval.gate import gate_tool_call, load_approval_config
        from bernstein.core.approval.models import ApprovalDecision, ApprovalTimeoutError

        config = load_approval_config(operator_root)
        if not config.interactive:
            click.echo(
                f"{match.reason}: rule '{match.rule_id}' needs an operator, and approvals are off "
                "(approvals.interactive in bernstein.yaml), so the call is refused",
                err=True,
            )
            raise SystemExit(_BLOCK)
        try:
            resolved = gate_tool_call(
                session_id=session_id,
                agent_role=agent_role,
                tool_name=tool_name,
                tool_args=args,
                workdir=operator_root,
                # An 'ask' rule asks for a person: the classifier may still
                # reject the call, but it may not approve it.
                config=replace(config, smart_auto_approve=False),
            )
        except ApprovalTimeoutError:
            click.echo(f"{match.reason}: approval gate: no decision within TTL for {tool_name}; denied", err=True)
            raise SystemExit(_BLOCK) from None
        if resolved is not None and resolved.decision is ApprovalDecision.REJECT:
            click.echo(f"{match.reason}: rejected: {resolved.reason}", err=True)
            raise SystemExit(_BLOCK)
        return True
    except SystemExit:
        raise
    except BaseException as exc:
        click.echo(f"permission rules could not be applied ({type(exc).__name__}); call refused", err=True)
        raise SystemExit(_BLOCK) from None


def _enforce_approval_gate(
    *,
    session_id: str,
    agent_role: str,
    tool_name: str,
    tool_args: dict[str, object],
    workdir: Path,
) -> None:
    """Put one tool call to the operator when the profile requires it (#4543).

    Returns normally when the call may proceed. Raises ``SystemExit(_BLOCK)``
    when the operator rejects it, or when the TTL expires — the queue's
    existing default-deny path, so the agent observes a denial rather than a
    hang.

    ``gate_tool_call`` owns the whole decision: the per-tool permission policy
    runs first and fail-closed, then the classifier (deny wins unconditionally,
    an APPROVE verdict short-circuits only when the operator opted in, and an
    ASK verdict falls through to human review), then the always-allow list.
    Only a call none of those decide reaches the queue, which is what keeps the
    default profile's behaviour unchanged.

    An *infrastructure* failure degrades to allow-through, matching this
    command's existing posture for an unreadable policy: the authoritative
    scheduler-side gate stays the sole enforcement point. A REJECT decision is
    not an infrastructure failure and always blocks.
    """
    from bernstein.core.approval.gate import gate_tool_call
    from bernstein.core.approval.models import ApprovalDecision, ApprovalTimeoutError

    try:
        resolved = gate_tool_call(
            session_id=session_id,
            agent_role=agent_role,
            tool_name=tool_name,
            tool_args=dict(tool_args),
            workdir=workdir,
        )
    except ApprovalTimeoutError:
        click.echo(
            f"approval gate: no decision within TTL for {tool_name}; denied",
            err=True,
        )
        raise SystemExit(_BLOCK) from None
    except Exception as exc:  # a gate defect must never wedge the worker
        logger.warning("approval gate skipped, exception type %s", type(exc).__name__)
        return

    if resolved is None:
        return
    if resolved.decision is ApprovalDecision.REJECT:
        # stderr is fed back to the model; exit 2 refuses the action.
        click.echo(resolved.reason or f"approval gate: {tool_name} rejected", err=True)
        raise SystemExit(_BLOCK)
    # ALLOW and ALWAYS both proceed. ALWAYS promotion happens inside the gate.


def _read_stdin_json() -> dict[str, object]:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _now() -> float:
    import time

    return time.time()
