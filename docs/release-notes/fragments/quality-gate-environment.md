## Quality-gate commands no longer inherit the whole environment

**Behaviour change.** Gate commands run code an agent wrote, and they used to
get every variable the orchestrator had, including provider keys and the
operator token. They now get a filtered environment: `PATH`, home, locale,
virtualenv, tool caches, proxy, certificate and Windows system variables, and
switches that restrict a tool, such as `UV_OFFLINE` or `GIT_ALLOW_PROTOCOL`.
`BERNSTEIN_AUTH_TOKEN`, `BERNSTEIN_AGENT_TOKEN`, the hook secret and
`CF_ACCESS_*` never reach a gate command.

If a gate needs another variable, such as `DATABASE_URL`, a private index
credential or `SSH_AUTH_SOCK`, list its name:

```yaml
quality_gates:
  env_passthrough: [DATABASE_URL]
```

**If you set a private package index or mirror in the environment, list it too.**
`PIP_INDEX_URL`, `UV_INDEX_URL`, `UV_DEFAULT_INDEX`, `npm_config_registry`,
`GOPROXY` and similar variables can hold a token, so they are withheld. Without
them tools may use the public registry, and could fetch a public package with the
same name as a private one. Bernstein logs a warning that names each one it
withheld. `GOFLAGS` is withheld as well.

Withholding `GOPRIVATE` can send private module paths to Go's public proxy and
checksum database; `env_passthrough: [GOPRIVATE]` passes it through.

Each gate run logs the other names it withheld once at `INFO`, and a failed gate
names a few of them in its details. Values are never shown. A password inside a
proxy URL still reaches gate commands.

Cached gate results from earlier versions are not reused. A cached coverage
baseline is kept: if coverage drops after the upgrade, check whether tests now
skip because a variable is missing.

Commands from `.bernstein/rules.yaml` still inherit the whole environment. This
is not a sandbox: a gate command still runs as the same user and can read that
user's files.
