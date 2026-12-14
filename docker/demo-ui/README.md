# Read-only web UI demo

A public, read-only Bernstein dashboard on a live run, for example
`demo.bernstein.run`. The sidebar shows `GH · v<version> · <sha>` and links to
that commit on GitHub.

| Property | Value |
|---|---|
| Run | A real `bernstein run --idle` on the built-in mock adapter, started and kept busy by `demo_supervisor.py` |
| Data | Tasks, agents, merges, the review board and the audit chain come from the run itself; approvals, 24 h of cost history, one mission and one fleet project are seeded at start |
| Writes | Refused with 405 (`BERNSTEIN_READONLY=1`); only the in-container orchestrator holds a writer token |
| Agents / provider keys | Mock agents only; no provider key is read and no model is called |
| Lifetime | State lives in tmpfs. The supervisor exits after `DEMO_RESET_AFTER_S` (6 h) or `DEMO_MAX_TASKS` (400) and the restart policy brings up a fresh board. The task server's per-tenant quota (100 tasks of any state, then HTTP 429) is raised to `DEMO_MAX_TASKS` + 100 in the demo project, so the reset ends a board, not the quota |
| Exposure | `127.0.0.1:${BERNSTEIN_DEMO_PORT:-18093}` and the `bernstein-demo-internal` network |
| Container | Read-only root filesystem, all capabilities dropped, 1.5 GB, state in tmpfs |

This is separate from `docker/demo/`, which runs real agents and needs a
provider key.

## What the supervisor does

`demo_supervisor.py` (standard library only) runs inside the container:

1. Builds a throwaway git project and a plan under `$DEMO_WORKDIR`.
2. Seeds what a mock run cannot produce by itself: pending tool-call
   approvals, cost history, a mission and a fleet config.
3. Starts `bernstein run --idle` with the read-only guard on. The mock adapter
   sleeps for `BERNSTEIN_MOCK_IDLE_MIN_S`-`BERNSTEIN_MOCK_IDLE_MAX_S` seconds
   and commits one note file per task, so merges, diffs and the review board
   have real content. The CLI wait is `DEMO_RESET_AFTER_S` plus five minutes
   for startup and shutdown, so the supervisor controls the timed reset.
4. Keeps one task queued (`DEMO_MIN_QUEUED`) so the run does not end when the
   plan drains. Three consecutive HTTP 429 responses during feeding trigger
   a fresh board. A successful feed or any other feed error clears the count.

Every title, note, approval and cost figure is invented for the demo.

Compose runs Docker's init as PID 1. It forwards signals to the supervisor
and reaps orphaned Git and shell processes. Without it, zombies can fill
the 512 PID slots while the HTTP server still answers `/health`.

## Run it

```bash
BERNSTEIN_BUILD_SHA=$(git rev-parse HEAD) \
  docker compose -f docker/demo-ui/compose.yaml up -d --build
open http://127.0.0.1:18093/ui/
```

On a host whose Docker default address pools are used up (`all predefined
address pools have been fully subnetted`), create the network once with an
explicit free subnet; compose then reuses it:

```bash
docker network create --subnet 10.254.253.208/28 \
  --label com.docker.compose.project=bernstein-demo \
  --label com.docker.compose.network=internal \
  bernstein-demo-internal
```

## Track a branch

`update.sh` fetches the branch (default `main`) and deploys the newest
first-parent commit, looking back at most `BERNSTEIN_DEMO_CI_LOOKBACK` (10)
commits, whose `CI gate` check run succeeded. The public GitHub API check
works without a token, including on Bash 3.2. Set `GITHUB_TOKEN` only if you
need a higher rate limit. If none of the checked commits has a passing
gate, the running build stays in place. The script tags the image
`bernstein-demo-ui:<sha>` and swaps the container. If the new build does not
pass `/health` within two minutes, the previous image is started again. A tip
without `docker/demo-ui/` is skipped and the running build stays. Run it from
a dedicated clone, for example from a systemd timer:

```ini
# /etc/systemd/system/bernstein-demo-update.service
[Service]
Type=oneshot
WorkingDirectory=/srv/bernstein-demo/src
ExecStart=/srv/bernstein-demo/src/docker/demo-ui/update.sh

# /etc/systemd/system/bernstein-demo-update.timer
[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
[Install]
WantedBy=timers.target
```

## Edge

`demo.caddy` is the public edge for Caddy 2.10: replace `demo.example.org`,
join the edge to `bernstein-demo-internal`, and it proxies to
`bernstein-demo:8052`.

- Only the paths the web UI and the review board read are proxied. The rest
  of the task server's API answers 404 at the edge, including `/status`, which
  reports the host's config file path.
- Write methods are refused at the edge as well as in the container.
- Event streams are never compressed and are flushed per event.
- The content security policy allows two inline scripts by hash (the web UI
  theme bootstrap and the review board page). After changing either script,
  recompute the hashes and update the `Content-Security-Policy` header:

  ```bash
  curl -s https://demo.example.org/ui/ | python3 docker/demo-ui/csp_hashes.py
  curl -s https://demo.example.org/dashboard/review-board | python3 docker/demo-ui/csp_hashes.py
  ```

- While the container restarts (reset or redeploy) a page load gets a short
  self-refreshing notice instead of a bare 502.

Validate before reloading: `caddy validate --config <Caddyfile>`.
