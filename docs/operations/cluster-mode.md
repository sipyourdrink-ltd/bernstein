# Cluster Mode

Audience: SREs running Bernstein on more than one host.

## Overview

Cluster mode lets one Bernstein server coordinate work across many remote
worker nodes. Use it when one host can no longer absorb the agent workload,
when you need fault tolerance across machines, or when teams want a single
multi-tenant control plane in front of dedicated worker pools (GPU boxes,
region-pinned hosts).

Do *not* reach for cluster mode for single-host workloads. The single-process
orchestrator is simpler, faster to debug, and avoids the network failure modes
covered below. The architecture is intentionally a coordinator-with-workers
topology, not peer-to-peer; if you only have one machine the extra moving
parts are pure overhead.

## Architecture

There is exactly one **central server** (`bernstein run --remote` - the `run`
command is also exposed under the hidden alias `conduct`; both dispatch the
same function) and zero-or-more **worker nodes** (`bernstein worker`).
Workers never talk to each other. They register with the central server, send
heartbeats, claim tasks, and report completion. All scheduling decisions
happen on the central server.

Quick start:

```bash
# 1) start a central server reachable from workers
bernstein run --remote --goal "Build feature X"

# 2) start one or more workers
bernstein worker --server http://central-host:8052
```

```text
                    +--------------------+
                    |  Central server    |
                    |  (FastAPI+task DB) |
                    |                    |
                    | NodeRegistry       |
                    | TaskStealPolicy    |
                    | ClusterAuthen-     |
                    | ticator            |
                    +--------+-----------+
                             |
              +--------------+----------------+
              |              |                |
       +------v-----+  +-----v------+  +------v-----+
       | bernstein  |  | bernstein  |  | bernstein  |
       | worker A   |  | worker B   |  | worker C   |
       | (GPU box)  |  | (us-east)  |  | (laptop)   |
       +------------+  +------------+  +------------+
```

Code references:

- `src/bernstein/core/protocols/cluster/cluster.py:37` - `NodeRegistry`,
  the in-memory (optionally disk-persisted) registry of nodes.
- `src/bernstein/core/protocols/cluster/cluster.py:340` - `TaskStealPolicy`
  matches over- and under-loaded nodes.
- `src/bernstein/core/protocols/cluster/cluster.py:396` -
  `NodeHeartbeatClient` library used by `bernstein worker` to call back.
- `src/bernstein/core/routes/task_cluster.py:25` - every cluster HTTP
  endpoint listed below.
- `src/bernstein/core/protocols/cluster/cluster_auth.py:49` -
  `ClusterAuthenticator` (JWT issuance, verification, revocation).
- `src/bernstein/cli/commands/worker_cmd.py:50` - `WorkerLoop`, the
  worker-side run loop.
- `src/bernstein/core/fleet/` - fleet aggregator that can roll up the same
  cluster status across multiple Bernstein projects (see
  `core/fleet/aggregator.py`).

## Worker setup

A worker process is a thin loop that registers, heartbeats, claims tasks for a
configured set of roles, and spawns local CLI agents to execute them
(`worker_cmd.py:355`). Start one with:

```bash
bernstein worker --server http://central:8052 --token "$BERNSTEIN_AUTH_TOKEN"
```

Common flags (`worker_cmd.py:371-430`):

| Flag                       | Default            | Purpose                                                               |
| -------------------------- | ------------------ | --------------------------------------------------------------------- |
| `--server URL`             | required           | Central server URL. Also reads `BERNSTEIN_SERVER_URL`.                 |
| `--token TOKEN`            | from env           | Bearer token for cluster auth. Also reads `BERNSTEIN_AUTH_TOKEN`.      |
| `--name NAME`              | hostname           | Worker name shown in `/cluster/nodes`.                                 |
| `--slots N`                | 6                  | Maximum concurrent agents on this worker (= node capacity).            |
| `--roles a,b,c`            | backend,qa,security,frontend | Roles this worker accepts.                                |
| `--label k=v`              | (repeat)           | Free-form labels for affinity routing.                                 |
| `--adapter NAME`           | auto-detect        | Which CLI agent to invoke (`claude`, `codex`, ...).                    |
| `--model NAME`             | adapter default    | Default model for tasks with no explicit `model`. Non-Claude adapters fall back to their own discovered default. |
| `--poll-interval SECONDS`  | 10                 | Task poll cadence.                                                     |
| `--poll-interval-ms MS`    | none               | Override poll cadence in milliseconds.                                 |
| `--heartbeat-interval-ms`  | 15000              | Heartbeat cadence.                                                     |

Capacity is set with `--slots`. Internally the worker tracks `available_slots
= max_agents - len(active_tasks)` and reports it on every heartbeat
(`worker_cmd.py:104-108`). Pick a value that reflects how many parallel
adapter processes the host can comfortably run. There is no auto-detection -
oversubscribing a worker just queues longer.

Run end with remote workers: the central orchestrator does not end a run while
any task is `claimed` or `in_progress`, whichever process holds it - its own
agent or a remote worker. A worker's claim belongs to no local agent, so the
run stays up until that claim finishes and the steps it unblocks are
scheduled. A step whose role no worker lists in `--roles` (for example
`reviewer`) is run by the central orchestrator's own spawner, or not at all
when the central runs with no local agents: list every role your plans use
across the workers.

Worker environment requirements:

- A logged-in CLI agent (`claude`, `codex`, `gemini`, `qwen`, `aider`).
  Auto-detection uses `agent_discovery.discover_agents_cached()`
  (`worker_cmd.py:38-46`).
- Python 3.12+ runtime with the same Bernstein version as the central server.
- Network reachability to the central server's HTTP port.
- **A git checkout of the target repository at the worker's workspace**
  (`--workdir`, default `cwd`; `/workspace` in the published cluster image).
  Every claimed task runs in a git worktree created under this path, so the
  workspace **must** be a git work tree with at least one commit. **Mount or
  clone the target repo there before starting the worker.** A worker whose
  workspace is not a usable git repository refuses to start (see *Workspace
  preflight* below) rather than registering and claiming tasks it cannot run.

> **Docker/Kubernetes:** the published image does *not* ship a git checkout at
> `/workspace`. Bind-mount the repo (`-v /path/to/repo:/workspace`) or run an
> init step that clones it, so `/workspace` is a git checkout with a commit
> before `bernstein worker` starts.

### Central behind Cloudflare Access

A central server can be published to workers outside its network through a
Cloudflare tunnel with an Access application in front of it. Access then
rejects, at the edge, every request without an Access service token, before
the server's own bearer check runs. Give the worker the service token as two
environment variables next to the bearer:

```bash
export CF_ACCESS_CLIENT_ID=<service-token client id>
export CF_ACCESS_CLIENT_SECRET=<service-token client secret>
bernstein worker --server https://central.example.com --token "$BERNSTEIN_AUTH_TOKEN"
```

When both are set, the worker sends `CF-Access-Client-Id` and
`CF-Access-Client-Secret` on every request (register, heartbeat, claim,
report). The same headers go out from every CLI call that talks to the server
(`bernstein task complete`, `bernstein status`), and both variables pass the
agent environment allowlist, so agents spawned on the worker reach the
central through the same edge. With only one of the two set, neither is sent,
and the edge's 403 shows the misconfiguration. The bearer token is still
required: Access decides whether a request may reach the server, and the
server still decides what the caller may do.

### Proxied and tunnelled workers: restarts and rate limits

| Variable | Default | Effect |
|---|---|---|
| `BERNSTEIN_TRUSTED_PROXY_IPS` | unset | Comma-separated proxy peer IPs whose `X-Forwarded-For` is honoured for rate-limit keys. |
| `BERNSTEIN_NODES_PERSIST_PATH` | unset | Absolute path of the node registry file. When set, registered nodes are always persisted there and reloaded as `offline` after a central restart; their next heartbeat brings them back `online`. Without it, persistence is only on when the task store lives in `.sdd/runtime/`. |
| `BERNSTEIN_RATE_LIMIT_WRITE_RPM` | 30 | Default per-client write (POST/PUT/PATCH/DELETE) limit per minute. |
| `BERNSTEIN_RATE_LIMIT_READ_RPM` | 300 | Default per-client read (GET/HEAD/OPTIONS) limit per minute. |
| `BERNSTEIN_RATE_LIMIT_HEARTBEAT_RPM` | 600 | Limit per minute for `POST /cluster/nodes/{id}/heartbeat` and `POST /agents/{id}/heartbeat` (with or without `/api/v1`). |

Heartbeats are counted in their own `heartbeat` bucket. Authenticated
heartbeats are keyed by the node or agent id in the path, so many workers
behind one proxy IP do not share one budget. Heartbeats without an
`Authorization` header stay keyed by client IP. Invalid or non-positive
values fall back to the defaults.

#### Proposed authenticated request buckets (not implemented)

The remaining part of issue #6609 needs an identity trust decision before
implementation. The RPM environment variables above already exist. Ordinary
task writes still share the resolved peer-IP bucket, including workers with a
valid cluster credential. `RequestRateLimitMiddleware` runs before
`SSOAuthMiddleware`, so authenticated request state is not available at that
point. A client-selected `x-bernstein-agent-id` is not proof of identity: even
a valid fleet-wide secret does not bind its holder to one particular agent.

Proposed boundary for review:

- Keep a pre-authentication IP budget for invalid or anonymous traffic.
- Add an identity budget only after the existing authenticator validates the
  credential. Derive its key from the authenticated tenant and principal;
  reject a conflicting agent-id header rather than trusting it.
- Retain peer-IP accounting for legacy/shared credentials until a server-side
  binding from credential to worker is approved. This means the proposal
  does not yet satisfy the shared-secret interpretation of the 50-worker
  acceptance case. Decide whether that case requires individual credentials
  or a new registered-worker credential binding; a header alone is insufficient.
- Decide the outer IP ceiling and whether it applies to verified traffic
  before moving middleware. Simply retaining the current 30-write ceiling
  outside authentication would still reject the 250-write acceptance case.
- Preserve current RPM defaults, trusted-proxy resolution, route permissions,
  seed-specific buckets, heartbeat accounting and SSE concurrency limits.
  Do not change any of them as a side effect of this proposal.

Numbered implementation test matrix (proposed, not shipped tests):

1. `test_authenticated_workers_do_not_share_the_proxy_write_budget`:
   50 distinct authenticated principals, five writes each from one peer,
   produce 250 accepted requests with the approved outer-ceiling policy.
2. `test_rotating_worker_headers_with_invalid_credentials_retains_ip_budget`:
   invalid credentials and 50 rotated headers share the original IP budget.
3. `test_authenticated_worker_cannot_select_another_principal_bucket`:
   a valid credential with a conflicting header cannot select another bucket.
4. `test_shared_cluster_secret_does_not_mint_unbounded_worker_buckets`:
   rotating headers under one shared secret obeys the approved binding policy.
5. `test_tenants_do_not_share_authenticated_worker_buckets`: equal local agent
   identifiers from different authenticated tenants remain distinct.
6. `test_request_rpm_environment_overrides_preserve_defaults_and_validation`:
   cover unset, positive, invalid and non-positive read/write values.
7. `test_authenticated_rate_limits_preserve_proxy_and_seed_bucket_policy`:
   exercise trusted/untrusted XFF, seed buckets, heartbeat and SSE limits
   through the production middleware stack.

Evidence on main at `b80e0aa71`: an in-process ASGI pytest fixture using the
real authenticator and limiter produced 30 successful task writes and 220
HTTP 429 responses for 50 valid-credential header identities. Its invalid-token
control produced 30 HTTP 401 responses and 220 HTTP 429 responses. No external
server was contacted. This is a failing reproduction, not a completed fix.

### Workspace preflight

Before it registers or accepts any claim, the worker verifies its workspace is
a usable git repository (`WorkerLoop._workspace_setup_error`). If the workspace
is missing, is not a git work tree, or is a git repo with no commits, the
worker prints an actionable setup error naming the path and **exits non-zero**
without registering. This prevents the failure mode where a worker registers,
claims a task, and then cannot spawn the agent (`git worktree add` -> `fatal:
not a git repository`), leaving the task stranded in `claimed` with no live
agent (#3018).

### Readiness signal

A worker is ready when it prints `Registered as node <id>` — the central
server has accepted its registration and it is eligible for claims. Until
that line appears the worker is not yet part of the cluster; it retries
registration on its poll interval, printing the connection error each time,
rather than exiting. Automation should wait on that line rather than on a
fixed delay, and `tests/integration/test_first_run_long_running_surfaces.py`
holds the surface to it.

## JWT node authentication

Cluster auth is JWT-based and is the recommended deployment mode in
production. The flow is:

1. **Server config** - pass a `ClusterAuthConfig(secret=..., require_auth=True)`
   into `ClusterAuthenticator` and mount it on
   `app.state.cluster_authenticator` (`cluster_auth.py:32-46`,
   `task_cluster.py:54`). When `require_auth=False`, the verifier returns a
   synthetic anonymous payload (`cluster_auth.py:113-121`) - useful for tests
   only.
2. **Token issuance** - the server issues a node token via
   `ClusterAuthenticator.issue_node_token(node_id)`
   (`cluster_auth.py:70-93`). By default the token carries
   `node:register` and `node:heartbeat` scopes; admin tokens additionally
   require `node:admin`.
3. **Worker presents token** - the worker sends `Authorization: Bearer
   <token>` on every cluster HTTP call (`worker_cmd.py:98-102`).
4. **Per-request verification** - `task_cluster._verify_cluster_auth()` resolves
   the required scope per route (`SCOPE_NODE_REGISTER`,
   `SCOPE_NODE_HEARTBEAT`, `SCOPE_NODE_ADMIN`) and rejects with HTTP 401 on
   any failure (`task_cluster.py:44-60`).
5. **Heartbeat-bound identity** - the heartbeat verifier checks that the
   token's `user_id` matches the path's `node_id`
   (`cluster_auth.py:262-265`); a stolen heartbeat token cannot be replayed
   against a different node.
6. **Revocation** - `revoke_token(token)` and `revoke_node(node_id)` mark a
   token unusable for subsequent verifications (`cluster_auth.py:174-191`).
   Token revocation is in-memory; for persistence across restarts use
   short-lived tokens (default 24h, `ClusterAuthConfig.token_expiry_hours`).

Default scopes, defined in `cluster_auth.py:23-25`:

| Scope             | Required by                                         |
| ----------------- | --------------------------------------------------- |
| `node:register`   | `POST /cluster/nodes`, `ClusterService.RegisterNode` |
| `node:heartbeat`  | `POST /cluster/nodes/{id}/heartbeat`, `POST /cluster/claims/gossip`, `ClusterService.Heartbeat`, `ClusterService.StreamHeartbeats` |
| `node:admin`      | `cordon`, `uncordon`, `drain`, `DELETE /cluster/nodes`, `POST /cluster/steal`, and their `ClusterService` counterparts |

`POST /cluster/steal` reassigns other nodes' claimed work from
caller-reported queue depths, so it is scoped with the node-registry
mutations rather than with gossip: gossip verifies each receipt's own
Ed25519 signature and chain link inside the handler, so its bearer scope
only has to establish fleet membership. A default node token carries
register + heartbeat, so triggering a rebalance uses the cluster secret or
an admin-scoped token — the same credential the drain and cordon primitives
already need.

The worker side of the flow lives in `worker_cmd.py:134-164` (registration)
and `:165-190` (heartbeat). A heartbeat for a node id the central does not
know returns HTTP 410 Gone with
`{"error": "node_unknown", "node_id": ..., "hint": "re-register via POST /cluster/nodes"}`;
the worker then re-registers automatically (it also accepts 404 from older
servers). Other node routes keep returning 404 for unknown ids.

### The gRPC cluster surface

`ClusterService` (`proto/bernstein/v1/cluster.proto`) mirrors the routes above
for node-to-node traffic. It is not started by anything in `src/` today; the
notes here apply once an operator wires `BernsteinGrpcServer.start()` into a
deployment.

- **Same scopes, gRPC status codes.** Pass the `ClusterAuthenticator` as
  `start(..., cluster_authenticator=...)` and every mutating RPC verifies it.
  A missing or invalid credential is refused `UNAUTHENTICATED`; a valid
  credential without the required scope is refused `PERMISSION_DENIED`. Reads
  (`ListNodes`, `GetClusterStatus`) are unauthenticated, matching
  `GET /cluster/nodes` and `GET /cluster/status`.
- **Where the credential goes.** In the `authorization` call metadata as
  `Bearer <token>` -- the gRPC counterpart of the HTTP header. Set
  `GrpcClientConfig.auth_token` to the cluster secret or an operator-minted
  node JWT.
- **`RegisterNodeResponse.auth_token`.** Populated with a node JWT minted
  against the registered node id, carrying `node:register` and
  `node:heartbeat` (not `node:admin`). `ClusterClient` adopts it for every
  subsequent call, so heartbeats travel under the node's own token rather than
  the join credential. With no authenticator wired the field stays empty --
  nothing would verify a token minted there.
- **Re-registration is idempotent on node identity.** `RegisterNode` resolves
  an existing entry by `(name, url)` and updates it. A worker that restarts
  therefore refreshes its row instead of adding one, and `GET /cluster/status`
  keeps counting its capacity once. A blank `name` or `url` never matches, so
  anonymous registrations stay distinct.
- **Insecure port.** Without `tls_cert_path` / `tls_key_path` the server binds
  an insecure port. Credential enforcement is unaffected -- it lives in the
  servicer, not the transport -- but node tokens then cross the wire in
  cleartext, and the server logs a warning saying so. Terminate TLS in front of
  the port or configure the cert pair.

## Operational primitives: drain / cordon / uncordon / steal

Every primitive is one HTTP POST. The server-side handlers all live in
`task_cluster.py` and ultimately call into `NodeRegistry`
(`cluster.py:155-185`).

| Operation                       | Endpoint                                        | What it does                                                            |
| ------------------------------- | ----------------------------------------------- | ----------------------------------------------------------------------- |
| **Cordon a node**               | `POST /cluster/nodes/{id}/cordon`               | Sets status to `CORDONED`. Node still heartbeats but is excluded from scheduling (`cluster.py:155-163`). |
| **Uncordon a node**             | `POST /cluster/nodes/{id}/uncordon`             | Restores `ONLINE` status from `CORDONED` or `DRAINING` (`cluster.py:165-174`). |
| **Drain a node**                | `POST /cluster/nodes/{id}/drain`                | Sets status to `DRAINING`. Equivalent to cordon + signal - agents finish their current tasks but no new work is assigned (`cluster.py:176-184`). |
| **Trigger task stealing**       | `POST /cluster/steal`                           | Server runs `TaskStealPolicy.find_steal_pairs()` and resets eligible tasks back to `open` so quieter nodes can claim them (`task_cluster.py:197-246`, `cluster.py:340-393`). |
| **Unregister (graceful exit)**  | `DELETE /cluster/nodes/{id}`                    | Removes the node from the registry. Workers call this on `SIGINT` / `SIGTERM` (`worker_cmd.py:310-322`). |

Task stealing thresholds (`cluster.py:351-358`):

- `overload_threshold=5` - a node with more than 5 queued tasks is a *donor*.
- `idle_threshold=2` - a node with at least 2 free slots is a *receiver*.
- `max_steal_per_tick=3` - at most 3 tasks move per call.

The body of `POST /cluster/steal` is `{"queue_depths": {"node-a": 7,
"node-b": 0, ...}}`; the response lists `(donor_node_id, receiver_node_id,
task_ids)` actions and a total count (`task_cluster.py:213-246`).

Operationally, drain is the right primitive for a planned restart: cordon →
drain → wait for `active_agents = 0` → unregister. Cordon is the right
primitive for an unhealthy host you want to investigate without rebooting.

## Cluster heartbeat settings

Set `cluster.node_heartbeat_interval_s` and `cluster.node_timeout_s` to integer
values in seconds. The defaults are `15` and `60`, respectively. To set the
server's listening address, use `bernstein serve --host` or
`BERNSTEIN_BIND_HOST`.

## Failure modes

Bernstein's cluster recovery is conservative - there is no global lock
service, no leader election, no consensus protocol. Behaviours below are
exact descriptions of what the code does today.

**A worker disappears (network partition, crash, host reboot).** The central
server keeps the node entry. Each tick the orchestrator (or any caller of
`NodeRegistry.mark_stale()`, `cluster.py:197-210`) checks
`last_heartbeat`; if it exceeds `node_timeout_s` the node is flipped to
`OFFLINE`. The node's claimed tasks are *not* automatically reassigned -
they remain in `claimed` status. Operators recover them with
`POST /cluster/steal` (donor=offline-node) or by deleting and re-claiming
the tasks. When the worker returns, its first heartbeat re-registers it
(`cluster.py:185-195`).

**Partial network partition (worker can heartbeat but not claim tasks).**
The worker's `_claim_task()` tolerates HTTP errors silently
(`worker_cmd.py:202-204`); the heartbeat path is independent. The node
appears healthy in `/cluster/status` but does no useful work. Detection:
watch for nodes with `available_slots == max_agents` despite
`active_agents == 0` and a non-zero pending task count.

**Server restart with active workers.** `NodeRegistry` optionally persists
to a SQLite WAL database (`.sdd/runtime/nodes.db` via `persist_path` in
`cluster.py` and `sqlite_node_store.py`). On startup operator-set `cordoned`
and `draining` statuses are preserved and all other loaded nodes start
`OFFLINE` until they heartbeat; if a legacy `nodes.json` sits next to an
empty `nodes.db`, its entries are imported once and archived as
`nodes.json.migrated`. Fresh tokens remain valid (JWT secret survives the
restart). Workers detect eviction via HTTP 410 (or 404 on older servers) on
heartbeat and re-register via `_register_with_retry()` (`worker_cmd.py`).

**Worker holds a stale token after revocation.** The next mutating call
returns 401. The worker does *not* automatically renew - issue a fresh
token externally and pass it via `BERNSTEIN_AUTH_TOKEN`. Heartbeats are
separately scoped, so a heartbeat-only token cannot be promoted to
`node:admin` operations.

**Worker's CLI adapter is missing or logged out.** Auto-detection falls
back to `"claude"` (`worker_cmd.py:46-47`). The `_spawn_agent()` call will
raise inside `AgentSpawner.spawn_for_task()` and the worker logs a warning
without crashing. Because the spawn failed *after* the task was claimed, the
worker releases the claim back to the pool via `POST /tasks/{id}/release`
(`WorkerLoop._release_task`), so the task returns to `open` and another node
can pick it up instead of being stranded in `claimed` (#3018).

**A remote worker completes a task without posting its output.** A worker
hands its result back as an artifact (`POST /tasks/{id}/artifacts`) before
`POST /tasks/{id}/complete`. The server records remote provenance at claim
time: when the claim owner (`claimed_by_session`) is a node in its registry,
`GET /tasks/next/{role}`, `POST /tasks/{id}/claim` and
`POST /tasks/claim-batch` store that node id on the task as
`claimed_by_node`. An orchestrator that names its own registered node only
through `node_id` (for the health gate) still owns the claim as its session,
so its claims stay local. Releasing, reopening, force-claiming, restart
recovery and node-departure recovery clear the field, and a later claim
overwrites it. Because the field lives on the task, it survives the worker
unregistering its node right after completing.

When a task carrying `claimed_by_node` completes with no verified artifact,
the janitor fails it with `artifact_missing_remote` instead of grading the
run checkout, where stale bytes at the declared output path, or a file that
already satisfies a `path_exists` signal, would otherwise pass it (#6611).
This applies to artifact-mode tasks, `code_diff` tasks with signals, and
code tasks with no completion signals, which no longer auto-verify when a
node claimed them. The task then takes the ordinary reopen budget. A task
without `claimed_by_node` (a local claim, or one recorded before this field
existed) is graded as before. The janitor reads the field from the task
payload it already holds, so the decision makes no network call and has no
timeout or auth failure mode of its own.

## Observability for cluster health

### Topology at a glance: `bernstein cluster status` / `nodes`

Two CLI subcommands render the registry without hand-rolling `curl`:

```console
$ bernstein cluster status
Cluster  topology=star  nodes=2/3 online
capacity: 4 active / 8 free / 18 total slots
                              Cluster Nodes
 Node ID       Name    Status   Adapter   Heartbeat   Claimed   Slots
 node-alpha    alpha   online   codex     4s                2     4/6
 node-bravo    bravo   online   claude    11s               2     4/6
 node-charlie  charlie offline  gemini    never             0     6/6

$ bernstein cluster nodes            # node table only
$ bernstein cluster nodes --json-output
```

- **Heartbeat** is the age since the node's last heartbeat (`never` for a
  persisted-but-not-yet-rejoined node).
- **Claimed** is the node's self-reported `active_agents` - the tasks it has
  claimed and is actively running.
- **Adapter** comes from the node's advertised `adapter` label (workers set it
  from their configured adapter; `-` when unset).
- Both accept `--server-url` (default `BERNSTEIN_SERVER_URL`) and
  `--json-output`. They read the endpoints below, so a stopped server prints a
  clear "cannot connect" hint instead of a stack trace.

### Watching the whole cluster in `bernstein live`

Point the TUI at the central the same way the CLI is pointed at it:

```console
$ BERNSTEIN_SERVER_URL=http://central:8052 BERNSTEIN_AUTH_TOKEN=<token> bernstein live
```

The AGENTS panel switches to a cluster view when the server URL is not a
loopback address, or when a local server has registered worker nodes. It
renders one line per node - name, status, adapter, `model` label when the node
advertises one, claimed count, free/total slots, heartbeat age - and under each
node the tasks it currently holds (`claimed` or `in_progress`), with task id,
role, title and time since claim. Tasks are placed under a node by the
`claimed_by_session` field of `GET /tasks`, which a worker sets to its node id
when it claims.

Node status is the server's: `online` is green, `degraded` and other
non-online states yellow, `offline` dim. A node that stops heartbeating keeps
its row, with a growing heartbeat age, until the node reaper marks it.

The cluster panel reads `/cluster/status` and pages active claims by status.
Claims can change between requests. The next poll refreshes the displayed list.
Against a remote server the dashboard panels skip local runtime data and disable local
save, local task comparison, hot restart, and local agent-limit controls.
The header shows the remote cluster active count and capacity. Press `q` to quit without
draining. A loopback server with no registered nodes keeps the single-machine
view.

Endpoints relevant to cluster operations:

- `GET /cluster/nodes[?status=online|cordoned|draining|offline]` - full
  node list (`task_cluster.py:163-177`).
- `GET /cluster/status` - aggregate summary (`task_cluster.py:180-194`):
  topology, total/online/offline node counts, total capacity, available
  slots, active agents, full node list.
- Per-node fields surfaced: `last_heartbeat`, `registered_at`,
  `capacity.{max_agents,available_slots,active_agents,gpu_available,supported_models}`,
  `labels`, `cell_ids` (`cluster.py:274-292`).

Pair these with the standard observability surface
(`/metrics`, `/grafana/dashboard`, `/slo`) - see
[Observability overview](observability-overview.md). The fleet aggregator
in `core/fleet/aggregator.py` is the right primitive when you have multiple
Bernstein projects you want rolled into a single dashboard; it scrapes each
project's `/cluster/status` and `/status` endpoints.

For node JWT issuance and revocation, audit events flow through the
standard audit log (`core/security/audit.py`); see
[Security and identity](security-and-identity.md) for the integrity
guarantees and how to export them.

## Governing workloads that are not ours

`bernstein cluster` and the Helm chart govern the orchestrator's own workload.
Agent workloads that run next to it on the same cluster are governed by
declaration instead: a workload carries the label `bernstein.io/govern` and is
inventoried, routed, and diffed without its manifest being edited by Bernstein.

```bash
kubectl get deploy,sts -A -o json > workloads.json
bernstein cluster govern-inventory --manifests workloads.json --json > inventory.json
```

The inventory holds one record per workload, not one per *governed* workload:

| Label                          | State        | Meaning                                              |
| ------------------------------ | ------------ | ---------------------------------------------------- |
| `bernstein.io/govern: enabled` | `governed`   | Telemetry is routed to the ingest boundary.          |
| `bernstein.io/govern: disabled`| `opted_out`  | Declined governance, still listed.                   |
| (no label)                     | `ungoverned` | Nobody enrolled it. Listed, so it can be found.      |

A label value that is neither spelling is refused rather than resolved to a
posture nobody declared, so a typo fails loudly instead of reading as "not
governed".

Pass a previous inventory to see what changed:

```bash
bernstein cluster govern-inventory --manifests workloads.json --previous inventory.json
```

A workload that drops the label reports `opted_out`; a workload that is gone from
the cluster reports `withdrawn`. The two are distinct, and neither is a row that
quietly stops appearing.

The inventory document is in the shape `bernstein govern plan` consumes, so
the same file feeds the posture diff without a second format. `inventory_hash`
is a pure function of the listing's contents, not its order: two operators
running against the same cluster get the same hash.

Governed workloads' OTLP spans reach the ingest boundary under the source label
`k8s:<namespace>/<kind>/<name>`, so the signed receipt names the workload the
spans came from. Nothing here sits in a workload's data path, and there is no
admission webhook: a workload is never blocked from starting.

## Remote delivery, base sync, and repository identity

Issue #6538 is implemented on main in three parts.

**Delivery.** After a clean agent exit the worker pushes `agent/{session_id}`
to its configured `origin` and reports the branch and head SHA on
`/tasks/{id}/complete` (`agent_branch` / `agent_sha`). The central fetches
that ref before its auto-commit hook, so the standard gate pipeline merges
the work as if the agent ran locally. A push failure fails the task instead
of completing it: work that never leaves the node is not a completion.

**Base sync.** Before spawning a claimed task, the worker fetches the run
branch from its configured `origin` - never a URL taken from the claim - and
fast-forwards the workspace checkout to the fetched head
(`WorkerLoop._sync_task_base`), so the task worktree branches from the run
branch's current head instead of the clone-time commit. A claim may carry
`base_ref` / `base_sha`: `base_ref` must match the workspace's checked-out
branch, and `base_sha` must be reachable from the fetched head. A failed
fetch, a non-fast-forwardable workspace, or an unreachable claimed base
refuses the claim; refusal releases the task back to the pool rather than
running it on a stale or unverified base.

**Repository identity.** Claim responses (`GET /tasks/next/{role}`) stamp
`repo_root_commit`, the central workspace's root commit. A worker whose
workspace root commit differs refuses the claim before any spawn and stops
claiming from that central (the mismatch is a property of the workspace, not
of one task); restart the worker with a checkout of the run's repository.
Claims with no stamped identity (an older central) are not checked.

Worker-side coverage lives in `tests/unit/test_worker_cmd_base_sync.py`
(worktree created from the fetched base SHA, fetch failure refuses the
claim, claimed `base_sha` must be reachable, repository mismatch refuses the
claim and latches) and `tests/unit/test_worker_cmd_reporting.py` (clean exit
reports branch and SHA, failed push fails the task);
`tests/unit/test_task_claim_repo_identity.py` pins the stamped claim
response field.

Still proposed (not implemented): a versioned execution context binding run,
task, attempt, repository identity, base ref and exact base SHA into one
structure (a root commit alone does not distinguish forks or separate runs);
the central stamping `base_ref` / `base_sha` on every claim; binding the
delivered branch and SHA to that context at acceptance time; and replacing
the delivery force-push with ordinary pushes only. The remaining matrix for
that work:

1. `test_remote_delivery_cannot_replace_existing_branch_history`:
   conflicting branch history and failing hooks stop delivery without a force
   update or hook bypass.
2. `test_remote_delivery_remains_pending_until_native_acceptance`:
   the actual coordinator rejects failed signals, approvals or merge gates;
   accepted work becomes a commit on the run branch before final closure.
3. `test_stale_remote_attempt_cannot_complete_a_reclaimed_task`:
   bind the report to its run/task/attempt and reject stale or duplicate reports
   according to the existing completion fencing contract.
4. `test_legacy_remote_claims_follow_the_approved_compatibility_policy`:
   missing context, artifact-mode tasks and coordinator restarts preserve the
   chosen compatibility and recovery behavior without guessing a base.

## Code pointers

| Concern                          | File                                                                            |
| -------------------------------- | ------------------------------------------------------------------------------- |
| Cluster routes                   | `src/bernstein/core/routes/task_cluster.py`                                     |
| NodeRegistry, persistence        | `src/bernstein/core/protocols/cluster/cluster.py`                               |
| SQLite WAL node store            | `src/bernstein/core/protocols/cluster/sqlite_node_store.py`                     |
| JWT cluster auth                 | `src/bernstein/core/protocols/cluster/cluster_auth.py`                          |
| Task-stealing policy             | `src/bernstein/core/protocols/cluster/cluster.py:340-393`                       |
| Worker CLI                       | `src/bernstein/cli/commands/worker_cmd.py`                                      |
| Worker run loop                  | `src/bernstein/cli/commands/worker_cmd.py:83-996`                               |
| Heartbeat client (library)       | `src/bernstein/core/protocols/cluster/cluster.py:396-...`                       |
| Cluster autoscaler (optional)    | `src/bernstein/core/protocols/cluster/cluster_autoscaler.py`                    |
| Fleet aggregator                 | `src/bernstein/core/fleet/aggregator.py`                                        |
| Workload governance inventory    | `src/bernstein/core/govern/cluster_inventory.py`                                |
| Models / data classes            | `src/bernstein/core/tasks/models.py` - `NodeInfo`, `NodeCapacity`, `NodeStatus`, `ClusterConfig` |


### Consistent hash ring primitive

The internal `HashRing` maps UTF-8 node keys to shard IDs using the first
eight SHA-256 bytes as a big-endian integer. Virtual-node keys are
`<shard-id>#<index>`; lookup selects the first clockwise token and wraps
around at the end. An empty ring rejects lookups. `ShardMap` keeps the
configured URL metadata for each local partition. When `cluster.shards` is
configured, the running `NodeRegistry` uses the ring to select separate local
storage partitions inside that one registry process. All existing node routes
operate on that storage; the URLs do not trigger remote requests.

The default is `shards: {}` and `shard_vnodes: 128`. Empty shards keep the
existing single dictionary, routes and persistence format unchanged. To opt in:

```yaml
cluster:
  enabled: true
  shards:
    partition-a: https://metadata.example/partition-a
    partition-b: https://metadata.example/partition-b
  shard_vnodes: 128
```

Shard IDs must be unique ASCII identifiers matching
`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`; at most 256 are accepted. URLs must be
absolute HTTP(S) URLs with a hostname and valid port, without credentials,
whitespace, ASCII control characters, query or fragment. A path prefix is allowed. `shard_vnodes` must be
an integer from 1 to 1024; booleans, floats and numeric strings are rejected.
Invalid values fail config loading, including direct `ClusterConfig` construction
(the runtime `shards` value is a tuple of ID/URL pairs).

### SQLite WAL node store and legacy JSON migration

At 2,000 nodes, rewriting a flat JSON snapshot on every heartbeat or node
transition becomes an `O(N)` bottleneck. `NodeRegistry` persists node records
in `.sdd/runtime/nodes.db` (or the path set in `BERNSTEIN_NODES_PERSIST_PATH`)
through `SQLiteNodeStore` in WAL mode:

- Registration, cordon, uncordon, drain, and telemetry-changing heartbeats
  write only the touched row via a single-row `UPSERT`; steady-state
  unchanged heartbeats coalesce disk writes to a 30-second interval, and
  `mark_stale()` updates timed-out rows in a single transaction.
- Operator-set `cordoned` and `draining` statuses survive central restarts;
  all other persisted nodes reload as `offline` until their next heartbeat.
- Passing a `.json` `persist_path` maps to the sibling `.db` file, and if a
  legacy `nodes.json` sits next to an empty `nodes.db` on startup, its entries
  (including persisted health readings) are imported once and `nodes.json` is
  renamed to `nodes.json.migrated`. Import completion is recorded in the same
  transaction as the rows. If archiving fails, the database stays writable
  and the leftover file is ignored on subsequent starts.
- A legacy JSON snapshot at a custom path such as `workers` is staged as
  `workers.legacy.json` before SQLite opens `workers`. On success the archive
  is `workers.legacy.json.migrated`.
- REST and gRPC registrations with the same nonempty name and URL reuse
  the existing worker ID, even when the requests overlap. The registration
  response and the log refer to that same ID. A missing name or URL
  prevents matching by identity.
- If SQLite rejects a registration, removal, cordon, uncordon or drain,
  the registry reports the error and keeps its previous state. Resolve the
  database error before retrying the operation.
- A failed write of stale worker status produces a warning. The reaper
  still excludes timed-out workers and releases their claims in memory.


This partitions storage inside one process and makes no distributed-scaling
guarantee. Ring membership is fixed for that registry's lifetime; restart reloads
the existing flat node file through the configured ring. Changing configuration
is not an online migration protocol. HTTP shard-map discovery, 421 responses,
forwarding and client/relay routing are outside this feature.

## Worker health telemetry

Heartbeats accept optional `disk_free_mb`, `mem_used_pct`, `mesh_rtt_ms` and
`platform` fields inside `capacity`. Existing payloads remain accepted.
Heartbeat responses, `GET /cluster/nodes` and `GET /cluster/status` return
the recorded telemetry in each node's `capacity`, with `null` for missing values.
The registry marks a worker `unhealthy:disk`, `unhealthy:memory` or
`unhealthy:mesh-rtt` when its reported telemetry exceeds the configured
thresholds. The registry skips unhealthy workers when selecting a node for a
task or choosing a recipient for task stealing. A `bernstein worker` pull
waits for recovery before claiming more work, and so does a claim for a
specific task by ID (#7853).

Both claim endpoints find the registered node behind a claim the same way.
The registry assigns each node an ID at registration, which is not the parent
orchestrator session a claim records as its owner, so the claim names the
node explicitly in a `node_id` query parameter; `claimed_by_session` stays
the recorded owner. A client that sends no `node_id` (older clients, the
`bernstein worker` loop, which passes its node ID as `claimed_by_session`)
is matched on `claimed_by_session` instead. The lookup keys on the presented
identifiers, never on the request URL, so deployments serving the registry
and the task server under separate URLs resolve the same node. A claimant
the task server's registry does not know - a single-host run with no
registration, or a node registered with a separate registry deployment -
is not gated: the health check can only judge a node the server can see.
A refused by-ID claim answers `409` and leaves the task open, so the
orchestrator's bounded claim retry picks it up again once the node reports
recovery.

Multiple reasons are comma separated. Recovery resets `unhealthy_since`.

Cluster seed keys `min_disk_free_mb` (512), `max_mem_used_pct` (95.0) and
`max_mesh_rtt_ms` (5000.0) set the thresholds. Missing telemetry contributes
no failure reason until the first reading. Omitting a later reading preserves
the last observed value. Local workers report free disk space for their workspace,
platform, and memory use when available. Mesh RTT is optional. The platform string is informational. Telemetry is not
a substitute for authentication, and does not override cordon/drain intent.

## Batch task assignment

`batch_assign(registry, tasks, *, preferred_labels=None, rng=None)` in
`src/bernstein/core/protocols/cluster/cluster.py` assigns a sequence of task
descriptors across `NodeInfo.is_schedulable` workers (`ONLINE`, `health == "ok"`,
and `available_slots > 0`). Each batch uses one snapshot of worker capacity
and labels. The returned nodes reflect that snapshot, and heartbeats received
during planning affect the next batch.

- Each task dict may specify `required_model` (matched against
  `capacity.supported_models`) and `require_gpu` (matched against
  `capacity.gpu_available`).
- When `preferred_labels` is given, candidates matching the highest number of
  label pairs are preferred first, spilling over to remaining eligible nodes
  once higher-affinity slots in the batch are exhausted.
- Among two or more eligible candidates in the selected affinity tier,
  power-of-two-choices samples two nodes and picks the one with more remaining
  slots, decrementing an in-memory slot counter per assignment while leaving
  live `NodeRegistry` capacity records untouched until workers claim or
  heartbeat.
