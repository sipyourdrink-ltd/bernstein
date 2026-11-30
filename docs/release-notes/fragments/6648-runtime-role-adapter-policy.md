## Load and enforce persisted role-adapter policy across runtime dispatch

`AgentSpawner` now loads `<workdir>/.sdd/security/role_adapter_policy.json` strictly on runtime dispatch and enforces per-role adapter allow-lists across cached adapter lookups, initial spawns, provider failovers, isolation/bridge/in-process backends, and crash-resume sessions (issue #6648).

- Reads persisted policy files through anchored `O_NOFOLLOW` regular-file descriptors, keeping genuinely absent files unrestricted while failing closed with `RolePolicyConfigError` on unreadable, symlinked, non-regular, invalid JSON/UTF-8, or mistyped policy files (such as string role values instead of arrays).
- Surfaces malformed or symlinked policy file errors explicitly in `bernstein security role-adapter-policy show|set|test` instead of falling back to unrestricted allow verdicts, and classifies `RoleAdapterDenied` as a non-transient abort in `SpawnAnalyzer`.
