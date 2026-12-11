#!/usr/bin/env bash
# Keep the UI demo on the latest commit of a branch (default: main).
#
# Run from a dedicated clone, by hand or from a timer:
#   docker/demo-ui/update.sh            # rebuild only if the branch moved
#   docker/demo-ui/update.sh --force    # rebuild the current tip anyway
#
# Each build is tagged bernstein-demo-ui:<sha>. A new build that does not turn
# healthy is replaced by the previous one, so a broken commit on the branch
# never takes the demo down. Previous images beyond the last three are pruned.
set -euo pipefail

BRANCH="${BERNSTEIN_DEMO_BRANCH:-main}"
REMOTE="${BERNSTEIN_DEMO_REMOTE:-origin}"
PORT="${BERNSTEIN_DEMO_PORT:-18093}"
KEEP="${BERNSTEIN_DEMO_KEEP_IMAGES:-3}"

repo="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
cd "$repo"
compose=(docker compose -f docker/demo-ui/compose.yaml)
log() { printf '[demo-ui] %s %s\n' "$(date -u +%FT%TZ)" "$*"; }

running_sha() {
    docker inspect -f '{{ index .Config.Labels "org.opencontainers.image.revision" }}' bernstein-demo 2>/dev/null || true
}

wait_healthy() {
    local _
    for _ in $(seq 1 60); do
        if curl -fsS -m 3 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    return 1
}

git fetch --quiet "$REMOTE" "$BRANCH"
target="$(git rev-parse "$REMOTE/$BRANCH")"
current="$(running_sha)"

if [[ "$target" == "$current" && "${1:-}" != "--force" ]]; then
    log "up to date at ${target:0:12}"
    exit 0
fi

# A branch tip without this directory cannot be built here (for example a
# branch that predates it); keep serving what runs now.
if ! git cat-file -e "$target:docker/demo-ui/compose.yaml" 2>/dev/null; then
    log "${target:0:12} has no docker/demo-ui; staying on ${current:0:12}"
    exit 0
fi

log "deploying ${target:0:12} (running: ${current:0:12})"
git checkout --quiet --detach "$target"

export BERNSTEIN_BUILD_SHA="$target"
"${compose[@]}" build --quiet
"${compose[@]}" up -d --no-build --force-recreate

if wait_healthy; then
    log "healthy at ${target:0:12}"
else
    log "build ${target:0:12} did not become healthy"
    if [[ -n "$current" ]] && docker image inspect "bernstein-demo-ui:$current" >/dev/null 2>&1; then
        log "rolling back to ${current:0:12}"
        git checkout --quiet --detach "$current"
        BERNSTEIN_BUILD_SHA="$current" "${compose[@]}" up -d --no-build --force-recreate
        if wait_healthy; then
            log "rolled back to ${current:0:12}"
        else
            log "rollback is not healthy either"
        fi
    fi
    exit 1
fi

# Keep the newest $KEEP images; the running one is always among them.
docker image ls bernstein-demo-ui --format '{{.CreatedAt}}\t{{.Repository}}:{{.Tag}}' \
    | sort -r | tail -n +"$((KEEP + 1))" | cut -f2 \
    | xargs -r docker image rm >/dev/null 2>&1 || true
