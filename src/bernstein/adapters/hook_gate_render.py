"""Render in-process verification-gate hooks for capable adapters (issue #2360).

A gate-capable adapter (see
:func:`bernstein.adapters._contract.in_process_gate_capability`) injects two
blocking hooks into the worker's config at spawn time:

* a **completion gate** (a Stop hook) that runs the task's required
  verification producers in-session and refuses to let the turn end while they
  fail;
* a **tool-permission matcher** (a PreToolUse hook on the write tools) that
  refuses an out-of-scope write in-session.

Both hooks shell out to ``bernstein hook-gate check``, which reads the hook
event JSON on stdin, evaluates the persisted policy, seals a gate receipt into
the audit chain, and exits ``2`` to block or ``0`` to allow. An adapter with no
blocking surface renders ``None`` and degrades to the authoritative
scheduler-side gate with no policy weakening (AC4).

This helper lives outside any single adapter module so every gate-capable
adapter can call it without importing another adapter (the adapters remain
independent).
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import sys
from typing import TYPE_CHECKING, Any

from bernstein.adapters._contract import (
    InProcessGateCapability,
    in_process_gate_capability,
)

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "GATE_MATCHER_TOOLS",
    "gate_capable",
    "render_gate_hooks",
    "render_rules_settings",
    "rules_hook_timeout",
]

#: Write tools the PreToolUse permission matcher targets, as a Claude Code
#: matcher alternation. Kept in sync with
#: :data:`bernstein.core.security.hook_gate.EDIT_TOOL_NAMES`.
GATE_MATCHER_TOOLS = "Write|Edit|MultiEdit|NotebookEdit"

# The console entrypoint. Hooks run with the worktree as cwd, so the CLI
# defaults its workdir to the current directory and reads the per-session
# policy from ``.sdd/runtime/hook_gate/<session>.json``.
_GATE_CLI = "bernstein hook-gate check"

#: Time the permission hook has besides waiting for an operator: to start, to
#: classify the call and to store an always-allow rule.
_HOOK_MARGIN_SECONDS = 60

#: Claude Code's own limit for a command hook that sets no ``timeout``.
_CLAUDE_HOOK_DEFAULT_SECONDS = 600


def gate_capable(adapter_name: str) -> bool:
    """Return True when ``adapter_name`` exposes a blocking in-process gate."""
    return in_process_gate_capability(adapter_name) is InProcessGateCapability.BLOCKING


def _gate_command(session_id: str, event: str) -> str:
    return f"{_GATE_CLI} --session {shlex.quote(session_id)} --event {shlex.quote(event)}"


def _permission_timeout(workdir: Path | None) -> int:
    """Return a hook timeout, in seconds, that outlasts the wait for an operator.

    Claude Code lets the call continue when a command hook times out. The
    gate's own timeout denies the call, so it has to come first. A short wait
    does not take the hook below the time it has by default.
    """
    from bernstein.core.approval.config import DEFAULT_TTL_SECONDS, SETTLE_LIMIT_SECONDS, load_approval_config

    wait = DEFAULT_TTL_SECONDS
    if workdir is not None:
        # A malformed value must not keep the agent from starting.
        with contextlib.suppress(TypeError, ValueError, OverflowError):
            wait = load_approval_config(workdir).timeout_seconds
    return max(_CLAUDE_HOOK_DEFAULT_SECONDS, wait + SETTLE_LIMIT_SECONDS + _HOOK_MARGIN_SECONDS)


def rules_hook_timeout() -> int:
    """Return a timeout, in seconds, for the hook that applies ``permission_rules:``.

    Claude Code lets the call continue when a command hook times out. This hook
    can wait in the approval queue too, so it has to outlast the longest wait
    that ``bernstein.yaml`` can set, and the recording of the decision.
    """
    from bernstein.core.approval.config import MAX_TTL_SECONDS, SETTLE_LIMIT_SECONDS

    return MAX_TTL_SECONDS + SETTLE_LIMIT_SECONDS + _HOOK_MARGIN_SECONDS


def render_gate_hooks(adapter_name: str, *, session_id: str, workdir: Path | None = None) -> dict[str, Any] | None:
    """Render the in-process gate hook block for ``adapter_name``.

    *workdir* is where the hooks will run. Its ``bernstein.yaml`` says how long
    a call may wait for approval, and the permission hook gets a longer timeout.

    Returns a Claude Code ``hooks`` mapping (PreToolUse permission matcher plus
    a blocking Stop completion gate) for a gate-capable adapter, or ``None`` for
    an adapter with no blocking surface (AC4 degrade).
    """
    if not gate_capable(adapter_name):
        return None

    pre_hook = {
        "type": "command",
        "command": _gate_command(session_id, "PreToolUse"),
        "timeout": _permission_timeout(workdir),
    }
    stop_hook = {"type": "command", "command": _gate_command(session_id, "Stop")}
    return {
        "PreToolUse": [{"matcher": GATE_MATCHER_TOOLS, "hooks": [pre_hook]}],
        "Stop": [{"matcher": "", "hooks": [stop_hook]}],
    }


def render_rules_settings(
    *, session_id: str, rules_token: str, worktree: str, operator_root: str, timeout_seconds: int
) -> str:
    """Render the ``--settings`` value that applies ``permission_rules:``.

    The hook and the rules travel on the agent's command line, so editing the
    project or worktree settings files does not replace them.
    ``disableAllHooks`` is pinned off because command-line settings outrank
    those files. Managed settings outrank the command line.

    The worktree is named on the command line because the hook runs in whatever
    directory the agent has changed to. ``PYTHONPATH`` is set to the value this
    process has, and ``-P`` keeps the current directory off the import path, so
    neither can be used to swap the gate from inside the session. Other
    variables that redirect Python are not covered. Any failure to run the gate
    is turned into exit 2, which refuses the call.
    """
    pythonpath = os.pathsep.join(
        os.path.abspath(entry) for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry
    )
    command = shlex.join(
        [
            sys.executable,
            "-P",
            "-m",
            "bernstein",
            "hook-gate",
            "check",
            "--session",
            session_id,
            "--event",
            "PreToolUse",
            "--rules",
            rules_token,
            "--workdir",
            worktree,
            "--operator-root",
            operator_root,
        ]
    )
    hook = {
        "type": "command",
        "command": f"PYTHONPATH={shlex.quote(pythonpath)} {command} || exit 2",
        "timeout": timeout_seconds,
    }
    return json.dumps({"disableAllHooks": False, "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [hook]}]}})
