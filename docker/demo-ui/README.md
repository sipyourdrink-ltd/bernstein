# Read-only web UI demo

A public, read-only Bernstein dashboard that always runs a known commit, for
example `demo.bernstein.run`. The sidebar shows `GH · v<version> · <sha>` and
links to that commit on GitHub.

| Property | Value |
|---|---|
| Data | 10 synthetic tasks from `seed_demo.py`, reseeded on every start |
| Writes | Refused with 405 (`BERNSTEIN_READONLY=1`) |
| Agents / provider keys | None; no model is called |
| Exposure | `127.0.0.1:${BERNSTEIN_DEMO_PORT:-18093}` and the `bernstein-demo-internal` network |
| Container | Read-only root filesystem, all capabilities dropped, 512 MB, state in tmpfs |

This is separate from `docker/demo/`, which runs real agents and needs a
provider key.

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

`update.sh` fetches the branch (default `main`), rebuilds when the tip moved,
tags the image `bernstein-demo-ui:<sha>`, and swaps the container. If the new
build does not pass `/health` within two minutes, the previous image is started
again. A tip without `docker/demo-ui/` is skipped and the running build stays.
Run it from a dedicated clone, for example from a systemd timer:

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

Terminate TLS in front of the container and pass only reads. With Caddy:

```caddyfile
demo.example.org {
  @write method POST PUT PATCH DELETE
  respond @write "Read-only demo" 405
  handle / {
    redir * /ui/ 302
  }
  handle {
    reverse_proxy bernstein-demo:8052   # edge joined to bernstein-demo-internal
  }
}
```
