#!/usr/bin/env python3
"""Seed a Bernstein task server with a small synthetic board for the UI demo.

Every task, summary and reason below is invented for the demo; no agent runs and
no model is called. The script talks to a *writable* server over HTTP, so it runs
before the public, read-only server starts (see ``entrypoint.sh``).

Usage: seed_demo.py [BASE_URL]   (default http://127.0.0.1:8099)
Standard library only, so it runs in the plain runtime image.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8099").rstrip("/")

# (title, description, role, priority, outcome, note)
# outcome: done | failed | blocked | running | open
TASKS: list[tuple[str, str, str, int, str, str]] = [
    (
        "Add rate limiting to the public API",
        "Token-bucket limiter on /api/* with per-key quotas and 429 + Retry-After.",
        "backend",
        1,
        "done",
        "Limiter merged behind a flag; 14 new tests, p95 latency unchanged.",
    ),
    (
        "Write migration for the audit_events table",
        "Add tenant_id and a composite index; backfill in batches of 10k.",
        "backend",
        1,
        "done",
        "Migration is reversible; backfill dry-run touched 0 rows on the fixture DB.",
    ),
    (
        "Document the approval workflow",
        "Explain who can approve high-risk tasks and how the audit trail records it.",
        "docs",
        2,
        "done",
        "New page under docs/governance with two diagrams and a worked example.",
    ),
    (
        "Fix flaky test_worktree_cleanup on macOS",
        "The test races the filesystem watcher; make cleanup deterministic.",
        "qa",
        2,
        "done",
        "Replaced the sleep with an explicit fsync + wait; 200/200 local runs green.",
    ),
    (
        "Upgrade the web UI to the new design tokens",
        "Swap ad-hoc colors for the semantic token set; no visual regressions.",
        "frontend",
        2,
        "running",
        "Tokens applied to 9 of 14 screens; snapshot diffs reviewed so far.",
    ),
    (
        "Add a cost ceiling per mission",
        "Stop dispatching new tasks once a mission crosses its budget.",
        "backend",
        1,
        "running",
        "Ceiling enforced in the scheduler; wiring the UI banner next.",
    ),
    (
        "Rotate the staging signing key",
        "High-risk change: needs an owner approval before it may run.",
        "security",
        1,
        "blocked",
        "Waiting for an owner approval (approval_required=true).",
    ),
    (
        "Port the CSV exporter to streaming",
        "Large exports should stream instead of buffering in memory.",
        "backend",
        3,
        "failed",
        "Janitor rejected the result: 2 tests failed on the 1M-row fixture.",
    ),
    (
        "Translate the onboarding guide to Hebrew",
        "RTL layout check included.",
        "docs",
        3,
        "open",
        "",
    ),
    (
        "Benchmark the scheduler at 500 queued tasks",
        "Record dispatch latency and memory; compare with the last release.",
        "qa",
        3,
        "open",
        "",
    ),
]


def _call(method: str, path: str, body: dict[str, object] | None = None) -> object:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def _wait_ready(deadline_s: float = 60.0) -> None:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            _call("GET", "/health")
            return
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)
    raise SystemExit(f"seed: server at {BASE} did not become ready")


def main() -> int:
    _wait_ready()
    existing = _call("GET", "/tasks")
    items = existing if isinstance(existing, list) else (existing or {}).get("items", [])  # type: ignore[union-attr]
    if items:
        print(f"seed: {len(items)} task(s) already present, nothing to do")
        return 0

    for title, description, role, priority, outcome, note in TASKS:
        task = _call(
            "POST",
            "/tasks",
            {
                "title": title,
                "description": description,
                "role": role,
                "priority": priority,
                "approval_required": outcome == "blocked",
                "risk_level": "high" if outcome == "blocked" else "low",
            },
        )
        task_id = task["id"]  # type: ignore[index]
        if outcome == "open":
            continue
        # Every other state starts from a claim; open -> blocked is not a legal transition.
        _call("POST", f"/tasks/{task_id}/claim")
        if outcome == "blocked":
            _call("POST", f"/tasks/{task_id}/block", {"reason": note})
        elif outcome == "running":
            _call("POST", f"/tasks/{task_id}/progress", {"message": note, "percent": 60})
        elif outcome == "done":
            _call("POST", f"/tasks/{task_id}/complete", {"result_summary": note})
        elif outcome == "failed":
            _call("POST", f"/tasks/{task_id}/fail", {"reason": note})

    print(f"seed: created {len(TASKS)} synthetic tasks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
