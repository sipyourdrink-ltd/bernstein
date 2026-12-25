## Quality-gate commands no longer inherit the whole environment

**Behaviour change.** Gate commands run code an agent wrote, and they used to
get every variable the orchestrator had, including provider keys and the
operator token. They now get a filtered environment: `PATH`, home, locale,
virtualenv, tool caches, proxy, certificate and Windows system variables.
`BERNSTEIN_AUTH_TOKEN`, `BERNSTEIN_AGENT_TOKEN`, the hook secret and
`CF_ACCESS_*` never reach a gate command.

If a gate needs another variable, such as `DATABASE_URL`, a private index
credential or `SSH_AUTH_SOCK`, list its name:

```yaml
quality_gates:
  env_passthrough: [DATABASE_URL]
```

Each gate run logs the names it withheld once at `INFO`, without values. Cached
gate results from earlier versions are not reused. A cached coverage baseline
is kept: if coverage drops after the upgrade, check whether tests now skip
because a variable is missing. This is not a sandbox: a gate command
still runs as the same user and can read that user's files.
