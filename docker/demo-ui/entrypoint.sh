#!/bin/sh
# Public UI demo: seed a synthetic board once, then serve it read-only.
#
# 1. If the state volume has no task log yet, start a private writable server on
#    loopback, run seed_demo.py against it, and stop it.
# 2. Serve the same state with BERNSTEIN_READONLY=1: every write method is
#    answered 405 before auth runs, so anonymous visitors can only read.
#
# Auth is disabled because the demo has nothing to protect: synthetic data, no
# provider keys, no runner. Read-only mode is what keeps it unchanged.
set -eu

cd /workspace
export BERNSTEIN_AUTH_DISABLED=1

if [ ! -s .sdd/runtime/tasks.jsonl ]; then
    python -m uvicorn bernstein.core.server:app --host 127.0.0.1 --port 8099 --log-level warning &
    seed_pid=$!
    if ! python /opt/bernstein-demo/seed_demo.py http://127.0.0.1:8099; then
        kill "$seed_pid" 2>/dev/null || true
        echo "demo-ui: seeding failed" >&2
        exit 1
    fi
    kill "$seed_pid"
    wait "$seed_pid" 2>/dev/null || true
fi

export BERNSTEIN_READONLY=1
exec python -m uvicorn bernstein.core.server:app \
    --host 0.0.0.0 --port 8052 \
    --proxy-headers --forwarded-allow-ips='*' \
    --log-level warning
