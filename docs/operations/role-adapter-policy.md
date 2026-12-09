# Role adapter defaults

The role adapter policy maps role names to adapter allow-lists in
`.sdd/security/role_adapter_policy.json`. A named role takes precedence over
the optional `*` default. Existing named empty lists remain unrestricted.

Configure a default for roles without their own entry:

```shell
bernstein security role-adapter-policy set --role '*' --allow claude
bernstein security role-adapter-policy show
bernstein security role-adapter-policy test --role new-role --adapter claude
```

Quote `'*'` so the shell does not expand it. No additional CLI flag is needed.
The JSON representation is the same mapping used by named roles:

```json
{
  "*": ["claude"],
  "docs": ["aider"],
  "backend": []
}
```

Here `docs` permits only `aider`; `backend` remains unrestricted because its
named entry is empty; other roles permit only `claude`. Omitting `*` preserves
the existing unrestricted behavior for roles with no entry.

Role keys match task roles **verbatim and case-sensitively** (for example,
`"Security"` does not match role `security`). Strict deployments should always
include a `"*"` entry (such as `"*": []` or `"*": ["claude"]`) so unlisted or
differently cased role names do not fall back to unrestricted access.

An empty default (`"*": []`) denies every adapter to unlisted roles. Set it
with `set --role '*'` and no `--allow` arguments. The `show` command reports
this as "no adapters allowed", and `test` returns exit code 1 for a denied
adapter and 0 for an allowed one.

## Scope

Runtime spawn, cached-adapter lookup, provider failover, isolation/bridge/in-process backends, and crash-resume paths in `AgentSpawner` load `.sdd/security/role_adapter_policy.json` from the active workspace root on each dispatch and enforce it before starting any agent process. The CLI (`show`, `set`, `test`) routes through the same workspace-root discovery, `.sdd`-anchored loader, adapter alias resolution, and active in-process policy checks as runtime enforcement so CLI checks and runtime dispatch apply identical acceptance and allow/deny rules.

- **Symlinked `.sdd` state root:** `<workdir>/.sdd` itself may be an operator-configured directory symlink (such as a blue-green or external state volume); when no policy file exists beneath it, dispatch remains unrestricted. Any broken `.sdd` symlink or any symlink **below** `.sdd` (`security/` or `role_adapter_policy.json`) fails closed via descriptor-anchored `O_NOFOLLOW` walks on POSIX and path-level `is_symlink()` checks on Windows (note that Windows lacks `O_NOFOLLOW` / `dir_fd`, leaving a check-then-open window).
- **Distributed cluster workers:** `bernstein worker` enforces the policy file located inside **each worker node's** `<workdir>/.sdd/security/role_adapter_policy.json`. Operators running distributed workers must deploy the policy file to every worker node; a worker node with no local policy file remains unrestricted by default.
- **Role-less CLI utilities:** Direct adapter commands that execute outside `AgentSpawner` without a task role (such as `bernstein adapter test`, `bernstein compare`, and comparative benchmarks) are not governed by `role_adapter_policy.json`.
- **Fail-closed & file protection:** A genuinely absent policy file remains unrestricted by default; an unreadable, symlinked, non-regular, oversized, duplicate-key, deeply nested, or malformed policy file fails closed in both runtime dispatch and the CLI (`show`, `set`, `test`). Because unsandboxed local agents with write access to `.sdd/security` could delete the file, operators requiring strict local isolation should restrict filesystem write permissions on `.sdd/security/role_adapter_policy.json` (or run agents inside sandboxed backends). A startup requirement that mandates a policy file's presence remains a separate opt-in contract.
