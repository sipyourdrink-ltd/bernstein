# In-process verification gates

Verification normally happens *after* a worker finishes: the scheduler
inspects results and re-dispatches on failure, paying a full round-trip for
every miss. A gate-capable adapter instead wires blocking hooks into the
worker's own runtime so the required checks run **inside the session**,
before the worker's turn ends.

## What it does

For a gate-capable adapter, Bernstein renders two hooks at spawn time:

| Hook | Trigger | Behaviour |
|---|---|---|
| Tool-permission matcher | `PreToolUse` on `Write` / `Edit` / `MultiEdit` / `NotebookEdit` | Refuses a write whose target falls outside the task's path allowlist. Realpath containment refuses a `..` traversal or an in-scope symlink that resolves outside the worktree. |
| Completion gate | `Stop` | Runs the task's *required* evidence producers in-session; refuses to let the turn end while any of them fail. |
| Interactive approval gate | `PreToolUse` | Puts a tool call the classifier does not auto-decide to the operator, and blocks the agent until it is resolved or the TTL expires. Off unless `approvals.interactive` is set. |

Both hooks shell out to:

```
bernstein hook-gate check --session <id> --event PreToolUse < event.json
bernstein hook-gate check --session <id> --event Stop < event.json
```

The command reads the hook event JSON on stdin, evaluates the policy
persisted at `.sdd/runtime/hook_gate/<session>.json` (written at spawn time
from the task's `owned_files` and required `evidence_producers`), and exits
`2` to block or `0` to allow.

## Which adapters support it

Only adapters with a genuine blocking hook surface are wired up. Currently:
`claude` and `claude_routine`. Every other adapter renders no gate hooks and
degrades to the scheduler-side gate with no policy weakening — there is no
partial or best-effort in-process enforcement for an adapter that lacks the
surface.

## Trust model

The in-process gate is **defence in depth and a cost optimisation**, not a
replacement for the authoritative check. The scheduler-side evidence gate
(`bernstein evidence show` / `verify`) remains authoritative and runs
regardless of what happened in-session.

Every gate outcome — a blocked completion or a refused out-of-scope write —
is sealed as the same signed, chain-anchored evidence bundle the
scheduler-side gate produces (via `bernstein audit verify`). A downstream
verifier cannot tell from the receipt schema whether enforcement fired
in-process or scheduler-side.

## Failure handling

Enforcement is fail-open on unexpected errors: a bug while sealing a receipt
must never wedge a worker, so sealing failures are logged and swallowed —
but a computed block/allow decision is always emitted from the check itself.
The check waits at most 15 seconds for the receipt and as long again for the
entry in the session's hook log. A decision whose receipt is not stored by then
applies all the same, and its log entry has an empty `receipt_task_id`.
An unsafe or unrecognised session id degrades to allow-through rather than
touching the filesystem with an unvalidated path.

A policy that enforces nothing (no path allowlist, no required producers) is
a pass-through: both hooks always allow.

## Source

`src/bernstein/adapters/hook_gate_render.py` (hook rendering per adapter),
`src/bernstein/core/security/hook_gate.py` (policy model and gate
evaluation), `src/bernstein/cli/commands/hook_gate_cmd.py`
(`bernstein hook-gate check`).


## Interactive tool-call approvals

Opt-in. With `approvals.interactive: false` — the default — nothing below
happens and the `PreToolUse` hook behaves exactly as it did before.

```yaml
# bernstein.yaml
approvals:
  interactive: true
  timeout_seconds: 600      # TTL, at most seven days; expiry denies, it does not hang
  smart_auto_approve: false # a classifier APPROVE verdict skips human review
```

With it on, a tool call reaching the `PreToolUse` hook is decided in this
order, and only a call none of these settle reaches the operator:

| Step | Outcome |
|---|---|
| Per-tool permission policy | A fail-closed profile rejects here regardless of whether approvals are on, so turning the queue off cannot bypass it. |
| Classifier deny-list | Denies unconditionally, headless included. |
| Classifier APPROVE | Skips the queue **only** when `smart_auto_approve` is set. |
| Classifier ASK | Falls through to human review — this is what enqueues. |
| Always-allow list | A matching tool+args pattern proceeds without asking. |
| Otherwise | Enqueued as a pending approval; the hook blocks. |

The classifier deny-list covers shell writes into the control plane
(`.sdd/`, `.bernstein/`): redirects (`>`, `>>`, `>|`, `&>`, `N>`) and
file-writing tools (`cp`, `mv`, `tee`, `install`, `rsync`, `sed -i`, ...)
are denied whether the target is relative, `./`-prefixed, absolute or quoted.
A redirect or write target containing a `..` segment is denied as well: an
agent works in a worktree under `.sdd/worktrees/<session>/`, so a path that
climbs out of it reaches the control plane without naming it, and the
classifier has no working directory to prove otherwise.

A pending call is a file under `.sdd/runtime/approvals` in the directory the
hook runs in. For an agent with its own worktree that is the worktree, not the
project root. There are two resolution surfaces:

| Surface | Requests it can decide |
|---|---|
| `bernstein approve --tool <id> --workdir <agent worktree>` (or `reject`) | Those pending in the directory given. The default is the current directory. |
| `GET /approvals/queue`, `POST /approvals/{id}/resolve` | Those in the server's own directory that were pending when the server opened its queue, or that the server queued itself. |

The server reads that directory once. Use the CLI for a call that an agent
queued later or in another worktree.

The waiting hook, the command line and the server are separate processes, so
the hook re-reads the resolution file four times a second. The first published
decision stands: a later resolver, the timeout and the sweeper neither replace
it nor add a second audit record.

Requests from an [ACP session](../reference/acp-bridge.md) are the exception.
Only that session's client, its cancellation or the timeout decides them.
A decision published by another process is ignored, even if it is signed, and
is set aside when the session records its own. The audit log then has both.

Each resolution file is signed, because agents can write to
`.sdd/runtime/approvals`. The key is derived from the audit master key, which
is stored outside the project. The signature covers the decision, the
principal, the time, the tool name, the arguments and the request it answers.

A file that is unsigned, altered or made for another request is never an
approval. As in the task approval gates, it counts as a rejection:

- A waiting call is refused at once. The refusal is recorded under
  `system:approval-queue/unverified-file` with the source `unverified-file`,
  not under the name in the file.
- A surface that already lists the request can still decide it. Whichever
  signed decision is published first stands.
- The refused file is kept as `<approval-id>.resolved.json.unverified`.

Files written before resolutions were signed also load as rejections. They are
left unchanged and never reopen a request.

A process running as the same OS user can read the audit key, so it can sign a
decision deliberately. The signature stops writes that only create, edit or
copy a file. It does not keep a file in place: a call whose decision file is
lost is denied at the timeout.

The hook runs in the agent's environment, which does not inherit
`BERNSTEIN_AUDIT_KEY_PATH` or `XDG_STATE_HOME`. If you use either to move the
audit key, the hook refuses the call, and the refusal names both variables:

- If the hook finds no usable key, it changes nothing. The decision file stays
  where it is, no key is created and no audit entry is added.
- If the hook finds a different key, it cannot tell the decision from a forged
  one. It sets the file aside as `.unverified`, publishes a rejection and adds
  a second audit entry, both under the key it found.

An empty key file counts as no usable key and is not replaced. If the file is
missing, a timeout without a decision, or a refused path, creates a key at the
default location; from then on the second case applies.

### Who resolved it

Every resolution names a principal: an identifier, how it was authenticated,
and the session or grant it acted under. There is no default, so a surface
that cannot name the decider cannot resolve.

| Surface | Identifier | Authentication method |
|---|---|---|
| HTTP with scoped tokens configured | the token's principal | `scoped-token` |
| HTTP with no tokens configured (loopback posture) | `dashboard-operator` | `loopback` |
| CLI | `os-user:<name>` | `local-shell` |
| TTL expiry, sweeper, policy deny, classifier auto-decision | `system:<component>` | `server-internal` |

An HTTP request that presents no valid token while scoped tokens *are*
configured is refused with `401` rather than resolved against an unnamed
caller. The `system:` namespace is reserved: a human principal may not use it
and a server-internal one must, so a decision the software made cannot be read
as a person's. The principal is written to the resolution sentinel under
`.sdd/runtime/approvals` and to the `human_approval_decision` audit-chain
event, whose actor is the principal's identifier.

The queue stages the resolution without a signature and appends the audit
event. Only then does it write the signed file, publish it and notify a waiter,
so no file counts as a decision before the audit log has it. An always-allow
decision also requires an `always_allow_promotion` event. If an audit write or the
final rename fails, the resolver receives an error and the request stays
pending. Restore storage access before retrying a still-valid request.
If the wait expires during an outage, the timeout still denies the call.
In the hook the denial takes at most about 15 seconds, even if another process
holds the queue or audit lock. In that case the rejection may not be recorded.
An ACP turn can take longer to end, but the call does not run. A resolver that
cannot take the queue lock within ten seconds gets an error.
A process that dies between the audit entry and the rename leaves an entry
for a decision that was never published. The request can then be decided
again, and only the published file says which entry counts.

The agent observes the decision as the hook's exit code: an allow (or an
always-allow promotion) lets the call proceed, a reject refuses it with the
operator's reason on stderr, and **TTL expiry is a denial, not a hang** — the
worker is never left waiting on an operator who never came back.

Claude Code has its own limit for a hook and lets the call continue when that
limit is reached. Bernstein therefore renders the `PreToolUse` hook with a
`timeout` 75 seconds longer than `approvals.timeout_seconds`, and never below
Claude Code's default of 600 seconds. The value is fixed when the agent starts,
so restart running agents after raising `timeout_seconds`.

### Review the arguments after resolution

Open `.sdd/runtime/approvals/<approval-id>.resolved.json` to recover the
`tool_name` and full `tool_args` that were queued. The same file records the
decision and principal for an allow, reject, or always-allow decision. It may
contain file contents or other sensitive inputs. Keep it with the private
workspace evidence when collecting a run for review.

To check that file, verify the audit chain with `bernstein audit verify` and
find the `human_approval_decision` event with the same `approval_id` and
`resolution_id` as the file. For always-allow, check both events against
those IDs. The chain can retain entries from an interrupted attempt. A retry
gets a new `resolution_id`, and only the published file identifies which
attempt the queue accepted.

Compare the decision event's `tool` with the file's `tool_name` and
`tool_args_sha256` with this digest of the stored arguments. This example
prints only the digest.

```python
import hashlib
import json
from pathlib import Path

record = json.loads(Path(".sdd/runtime/approvals/<approval-id>.resolved.json").read_text())
encoded = json.dumps(record["tool_args"], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
print(hashlib.sha256(encoded.encode("ascii")).hexdigest())
```

Older decisions can lack a `resolution_id` or the argument evidence.
Earlier versions could also publish a resolution without an audit entry.
In that case the file alone cannot establish a verified decision.

### Coverage caveat

The `PreToolUse` matcher is registered for write tools only
(`Write|Edit|MultiEdit|NotebookEdit`), so those are the calls the gate
currently sees. Bash and other tools do not reach it, even though the
classifier is largely written about shell commands. Widening the matcher is a
separate change.

### Failure posture

An infrastructure failure inside the gate degrades to allow-through, matching
this command's existing behaviour for an unreadable policy: the authoritative
scheduler-side gate stays the sole enforcement point. A reject decision is not
an infrastructure failure and always blocks.

The approval queue is the exception. A call that needs an operator's decision
is refused when the queue cannot be opened, written or read. A single unusable
request file is skipped with a warning and does not affect other requests.
