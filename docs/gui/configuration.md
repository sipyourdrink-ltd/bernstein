---
title: Configuration
description: Environment variables, theme selection, and fleet mode toggle for the Bernstein GUI.
tags:
  - gui
  - configuration
---

# Configuration

## Environment variables

| Variable                    | Default     | Effect                                                  |
|-----------------------------|-------------|---------------------------------------------------------|
| `BERNSTEIN_AUTH_TOKEN`      | auto-gen    | Bearer token for `/api/v1/*`. SPA reads from `localStorage.bernstein_token`. On loopback `gui serve` (`127.0.0.1`/`localhost`/`::1`, including `--no-open` and `--dev`), reused from `.sdd/runtime/auth.token` when `.sdd/` exists or minted ephemerally for the session; never auto-minted on `--tunnel` or non-loopback binds. |
| `BERNSTEIN_AUTH_DISABLED`   | unset       | Set to `1` / `true` / `yes` / `on` to bypass auth. Logs a loud warning. **Never on a network-reachable host.** |
| `BERNSTEIN_HOOK_SECRET`     | unset       | HMAC secret for hook endpoints. Falls back to `BERNSTEIN_AUTH_TOKEN` if unset. |
| `BERNSTEIN_MOCK_IDLE`       | unset       | When `1`, mock adapter keeps each spawned agent busy (heartbeat, synthetic token usage, log lines) instead of running its script. Set automatically by `bernstein run --idle`. |
| `BERNSTEIN_MOCK_IDLE_MIN_S` | `15`        | Lower bound of per-spawn idle time, seconds.            |
| `BERNSTEIN_MOCK_IDLE_MAX_S` | `120`       | Upper bound of per-spawn idle time, seconds.            |
| `BERNSTEIN_MOCK_IDLE_STEP_S` | `3`        | Seconds between an idle agent's heartbeat, usage and log updates. |

Auth source: `src/bernstein/core/security/auth_middleware.py`. Idle source: `src/bernstein/cli/run_bootstrap.py` and `src/bernstein/adapters/mock.py`.

## Token plumbing

```text
operator shell  ──BERNSTEIN_AUTH_TOKEN (or .sdd/runtime/auth.token)──▶  bernstein gui serve / run  ──▶  /api/v1/*
                                                                              │
                                                                              ├── auto-open loopback: /ui/#t=<token> (scrubbed on load)
                                                                              └── --no-open / --dev: .sdd/runtime/auth.token in a .sdd/ workspace, else printed on a terminal
operator browser  ──localStorage.bernstein_token──▶  Authorization: Bearer ...
```

Set the browser side once per machine. The UI asks for it whenever the server
refuses the stored token (a banner under the top bar, or **Settings → Auth
token**); from devtools:

```js
localStorage.setItem("bernstein_token", "<value of BERNSTEIN_AUTH_TOKEN>")
```

## Dashboard tokens

The `/dashboard*` and `/api/v1/dashboard/*` surfaces require a separate scoped credential (`#2366`): on a loopback bind an operator token is issued and printed at startup (`Dashboard token`), and a non-loopback bind refuses to start until one is configured. Issue read-only (`viewer`) or read-write (`operator`) tokens with `bernstein auth dashboard-token issue --principal <name> --scope viewer`; `#2366` tokens do not unlock general `/api/v1/*` routes or `/api/v1/events`. Token grants are audit events and write authorizations are signed governance records in the `dashboard-auth` lineage run.

## Theme

- The SPA uses Tailwind 3 with shadcn/ui CSS variables. Light + dark are toggled by the `.dark` class on `<html>`.
- Tokens are defined in `web/src/index.css`.
- The theme respects `prefers-color-scheme` on first load and persists the operator's explicit choice via `localStorage`.
- `prefers-reduced-motion: reduce` disables non-essential transitions (motion spec in `web/src/lib/motion.ts`).

## Fleet mode toggle

- The topbar contains a `Single / Fleet` segmented control (defined in `web/src/components/AppShell.tsx`).
- **Single** - current process only. Reads `/api/v1/*` from one server.
- **Fleet** - multi-project view, backed by the fleet dashboard subsystem (`src/bernstein/core/fleet/`). Requires a fleet-enabled server.
- Enabling Fleet in the header opens the Fleet view (`/fleet`). Disabling it while there returns to Tasks; toggling it from another view leaves you on that view.
- The **Fleet mode** checkbox in Settings saves the preference to browser storage. The header reads that preference on the next page reload; changing the checkbox does not immediately change the current view.
- Fleet URLs with `?fleet=1` are shareable: opening one starts in Fleet mode, taking precedence over the locally saved preference. Configure the fleet endpoint upstream - see [Fleet (multi-project)](../operations/fleet.md).

## Build chip and `/health/deps`

The footer build chip reads `GET /api/v1/gui-meta` for `version` / `commit` / `build_time`, and `GET /health/deps` for the green/red status dot. Source: `src/bernstein/gui/__init__.py` (`gui_meta` route).
