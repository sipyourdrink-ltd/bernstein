# Native host evidence, 16 December 2026

Windows x64 at `c274c5a27`. See the [inventory](distribution.md) and
[earlier verification record](agent-plugin-verification.md). All inputs
were public or synthetic. No delegated run or production change occurred.

## VS Code 1.150.0

Use a fresh profile and extension directory for each source. For example,
in a POSIX shell with the VS Code CLI on PATH, run

```sh
profile=$(mktemp -d)
isolated_code() {
  code --user-data-dir "$profile/user" --extensions-dir "$profile/extensions" --disable-telemetry "$@"
}
isolated_code --list-extensions --show-versions
isolated_code --install-extension alex-chernysh.bernstein@0.2.1
isolated_code --list-extensions --show-versions
isolated_code --uninstall-extension alex-chernysh.bernstein
isolated_code --list-extensions --show-versions
```

| Source | Result |
| --- | --- |
| [Marketplace](https://marketplace.visualstudio.com/items?itemName=alex-chernysh.bernstein) | Clean install by ID selected alex-chernysh.bernstein@0.2.1. |
| [Open VSX](https://open-vsx.org/api/alex-chernysh/bernstein/0.2.1) | Installed the [VSIX](https://open-vsx.org/api/alex-chernysh/bernstein/0.2.1/file/alex-chernysh.bernstein-0.2.1.vsix) with `isolated_code --install-extension ./open.vsix`. SHA-256 `e86cb862b68c5dbb857f8f73674d37e8486e9ba165fdaf6152586c17d03c33d1`. Same ID and version. |
| Local builds | Installed 0.2.0 from `674918008b` followed by 0.2.1 from `c274c5a27` with the latter's dependency tree for both. Only 0.2.1 remained listed. |

Both stores installed identical `dist/extension.js` bytes with SHA-256
`529ad8b0c9292917b0ab83138a4e784a41ebd3ad0d44af790ffaa1934de7d164`.
The checkout produced `482fd9a4b4c19508c2377dc45677ed6db772a8cea80d720d02702955f7515f90`.
The current build differs from the stores despite sharing a version.
Both downloaded license files say MIT. See the [release hold](https://github.com/sipyourdrink-ltd/bernstein/blob/main/packages/vscode/PUBLISH.md).

Only the local upgrade was activated. An extension-host test called
`activate()`, observed `isActive=true` and executed `bernstein.refresh`.
The profile pointed at a loopback fixture with one completed task, zero
agents and zero cost. It rejected writes and authorization headers. Two
GETs reached `/dashboard/data` and one reached `/events`. No task control,
approval or Start command ran. Receipt checks were separate.

All three uninstall checks returned empty extension lists and empty
extensions.json arrays. Package directories remained on disk and the
local profile retained its settings. Close the host and discard only
disposable test directories. Never clear a shared profile.

## Codex CLI 0.178.0

In a fresh `CODEX_HOME`, Codex app-server `skills/list` with forced reload
went from absent to enabled after copying the extracted package's
`skills/bernstein-run` into the profile's skills directory, then back to
absent after removal. Automatic ZIP import remains unverified.

The first bridge launch failed on a stale Python environment missing
`mcp.server.mcpserver`. A clean `uv sync --frozen --no-dev` supplied
MCP 2.3.0 on Python 3.14.3. Use an isolated profile and the pinned binary.
[Codex configuration](https://developers.openai.com/codex/mcp/) for each
run follows. Enable only one block at a time.

```toml
[mcp_servers.bernstein]
command = "/absolute/path/to/.venv/bin/bernstein"
args = ["mcp"]
cwd = "/absolute/path/to/extracted-package"
enabled_tools = ["bernstein_status", "bernstein_run_status"]
startup_timeout_sec = 60
```

```toml
[mcp_servers.bernstein]
url = "https://mcp.bernstein.run/mcp"
enabled_tools = ["server_info", "verify_receipt"]
```

Copy the [public journal](https://github.com/sipyourdrink-ltd/bernstein/blob/main/tests/fixtures/runs/trust-record-vector-solo.jsonl)
to `.sdd/runs/solo/journal.jsonl` in the isolated package directory.
Bind a GET-only synthetic coordinator at 127.0.0.1:8052 before starting
the local bridge. Stop if the port is occupied. Return
`{"total":1,"done":1,"cost_usd":0}` on `/status`. Use a read-only ephemeral
thread with `mcpServer/tool/call`. No model turn or shell tool is needed.

| UTC | Tool and arguments | Observed response |
| --- | --- | --- |
| 13:25:08 | `bernstein_status` with `{}` | HTTP 200, live, one done of one, zero cost, no error |
| 13:25:08 | `bernstein_run_status` twice with `{"run_id":"solo"}` | Both completed with receiptHash `b6ea3417b04b9fac123b3f0d98b8287fb27ecf74fdce39f30740a80df9989a5e` |
| 13:26:23 | `server_info` with `{}` | Hosted data version v3.19.2. Deployment revision unknown. |
| 13:26:23 | `verify_receipt` with the [public vector](https://github.com/sipyourdrink-ltd/bernstein-mcp/blob/d49c05a30f87db46d5dc544dcbe04f60a2a894b1/vectors/valid-short-with-audit-range.json) input object as receipt | Valid, SHA-256 `3c34a53c46f3d6f3f4b79be679537e864ed8effec655f5cacc78494780a6e70d`. All ten checks matched expected, including unverifiable audit HMAC. |

Argument SHA-256 values use sorted compact UTF-8 JSON. Empty object
`44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a`,
solo `f2bf9b83ee092e798b09b02e12e1f1832328d0cad9470379919958daff7d0868`,
public receipt `6046002a01f141786fd898756b0469c7c8fa2923ee0a575d92876f6e6bc984f2`.
The CRLF journal SHA-256 stayed
`18f26773f6e712dff1a907a09e07c1249ca12f996bf38455d3cb7ef6443f5005`.
The hosted vector is independent of the local journal. No producer or
verdict key was independently authenticated.

After each run the isolated registration was removed and `codex mcp list`
reported no servers. Both clients ran locally. A hosted assistant install
and removal remain open under [#8367](https://github.com/sipyourdrink-ltd/bernstein/issues/8367).
