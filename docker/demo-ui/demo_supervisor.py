#!/usr/bin/env python3
"""Run the public live demo: a real Bernstein run on the mock adapter, read-only.

What it does, in order:

1. Builds a throwaway git project under ``$DEMO_WORKDIR`` (tmpfs) with a small
   synthetic codebase and a plan.
2. Seeds the parts of the dashboard a mock run cannot produce by itself:
   pending tool-call approvals, 24 h of synthetic cost history, a mission,
   and a fleet config that lists this project.
3. Starts ``bernstein run --idle`` (mock adapter, no model, no provider key)
   with ``BERNSTEIN_READONLY=1``. The orchestrator's own writes carry the
   writer token; every other write gets 405.
4. Keeps the board moving: whenever fewer than ``DEMO_MIN_QUEUED`` tasks wait
   unclaimed, adds the next task from a fixed pool.
5. After ``DEMO_RESET_AFTER_S`` (or when the board passes ``DEMO_MAX_TASKS``)
   stops the run and exits 0; the container restart policy brings up a fresh
   board, and the SPA reconnects on its own.

Every title, note, approval and cost figure here is invented for the demo.
Standard library only, so it runs in the plain runtime image.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

WORKDIR = Path(os.environ.get("DEMO_WORKDIR", "/workspace/demo"))
PORT = int(os.environ.get("DEMO_PORT", "8052"))
BASE = f"http://127.0.0.1:{PORT}"
MIN_QUEUED = int(os.environ.get("DEMO_MIN_QUEUED", "1"))
MAX_TASKS = int(os.environ.get("DEMO_MAX_TASKS", "400"))
RESET_AFTER_S = int(os.environ.get("DEMO_RESET_AFTER_S", str(6 * 3600)))
# Let the supervisor finish startup and shut down before the CLI wait expires.
RUN_WAIT_GRACE_S = 300
TICK_S = float(os.environ.get("DEMO_TICK_S", "4"))
TOKEN = os.environ.get("DEMO_WRITER_TOKEN") or secrets.token_urlsafe(32)
# The task server answers POST /tasks with 429 once a tenant holds
# ``quota.max_tasks`` tasks in any state, done ones included, and the stock
# quota is 100. A board is fed well past that, so the quota is lifted above
# MAX_TASKS and this supervisor's own reset is what ends a board.
DEFAULT_TENANT = "default"
QUOTA_HEADROOM = 100
# Refused feeds (HTTP 429) in a row after which the board is reset rather than
# left to drain: the run ends once nothing is open and no agent is alive.
QUOTA_RESET_AFTER = 3

PLAN = """\
name: "Payments service hardening"
description: "Live demo plan. Every step runs on the mock adapter; no model is called."
cli: mock
max_agents: 3
stages:
  - name: "Foundations"
    steps:
      - title: "Add idempotency keys to POST /charges"
        role: backend
        description: "Store a request hash per Idempotency-Key and replay the first response."
      - title: "Write contract tests for the refunds API"
        role: qa
        description: "Cover partial refunds, double refunds and currency mismatch."
      - title: "Document the retry policy"
        role: docs
        description: "Explain backoff, jitter and which errors are retried."
  - name: "Hardening"
    steps:
      - title: "Rate-limit the webhook receiver"
        role: backend
        description: "Token bucket per merchant; 429 with Retry-After."
      - title: "Rotate the webhook signing secret"
        role: security
        description: "Dual-secret window so in-flight deliveries still verify."
      - title: "Add a p95 latency panel to the dashboard"
        role: frontend
        description: "Chart dispatch latency next to the error budget."
"""

# Tasks the feeder adds once the plan has drained: (title, role, description).
POOL: list[tuple[str, str, str]] = [
    ("Add structured logging to the settlement job", "backend", "JSON lines with a request id on every record."),
    ("Cover currency rounding with property tests", "qa", "Hypothesis strategies for all ISO 4217 minor units."),
    ("Explain the ledger invariants in the README", "docs", "Double entry, idempotency, and what reconciles nightly."),
    ("Move webhook retries to a durable queue", "backend", "Survive a restart without losing a delivery."),
    ("Pin the base image by digest", "security", "Reproducible builds; renovate bumps the digest."),
    ("Show refund status on the order page", "frontend", "Pending, settled and failed states with timestamps."),
    ("Add a canary check for the payouts API", "qa", "Synthetic payout every 5 minutes against staging."),
    ("Split the charges module by provider", "backend", "One adapter per provider behind a common interface."),
    ("Document on-call runbooks for payment failures", "docs", "Decline spikes, provider outages, stuck payouts."),
    ("Mask card numbers in error reports", "security", "Keep the last four digits only."),
    ("Add keyboard shortcuts to the dispute queue", "frontend", "j/k to move, a/r to accept or reject."),
    ("Benchmark the ledger export at 1M rows", "qa", "Record time and peak memory; compare with last release."),
]

FILES: dict[str, str] = {
    "README.md": "# payments-service\n\nSynthetic project for the Bernstein live demo.\n",
    "src/payments/charges.py": (
        "def create_charge(amount_minor: int, currency: str) -> dict:\n"
        '    return {"amount": amount_minor, "currency": currency, "status": "pending"}\n'
    ),
    "src/payments/refunds.py": (
        "def refund(charge: dict, amount_minor: int) -> dict:\n"
        '    return {"charge": charge, "amount": amount_minor, "status": "pending"}\n'
    ),
    "tests/test_charges.py": (
        "from payments.charges import create_charge\n\n\n"
        "def test_create_charge_is_pending():\n"
        '    assert create_charge(100, "EUR")["status"] == "pending"\n'
    ),
}

APPROVALS: list[dict[str, Any]] = [
    {
        "agent_role": "security",
        "tool_name": "Bash",
        "tool_args": {"command": "vault kv put secret/webhooks/signing next=@new.pem"},
    },
    {
        "agent_role": "backend",
        "tool_name": "Write",
        "tool_args": {"file_path": "migrations/0042_idempotency_keys.sql", "bytes": 1840},
    },
    {
        "agent_role": "frontend",
        "tool_name": "WebFetch",
        "tool_args": {"url": "https://status.example.com/api/v2/summary.json"},
    },
]


def log(msg: str) -> None:
    print(f"[demo] {time.strftime('%H:%M:%S')} {msg}", flush=True)


def _git(*args: str) -> None:
    # The commits stay in this container's throwaway repository. The address is
    # the recognised automation identity that
    # tests/unit/test_commit_identity_workflow_yaml.py requires of every
    # generated commit in the tree; the name says what made it.
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=bernstein-demo",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            *args,
        ],
        cwd=WORKDIR,
        check=True,
        capture_output=True,
        timeout=60,
    )


def build_project() -> None:
    if WORKDIR.exists():
        shutil.rmtree(WORKDIR)
    WORKDIR.mkdir(parents=True)
    for rel, text in FILES.items():
        path = WORKDIR / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (WORKDIR / ".gitignore").write_text(".sdd/\nplan.yaml\nmission.json\n", encoding="utf-8")
    _git("init", "-q", "-b", "main")
    _git("add", ".")
    _git("commit", "-q", "-m", "payments-service: initial import")
    _git("checkout", "-q", "-b", "demo")
    (WORKDIR / "plan.yaml").write_text(PLAN, encoding="utf-8")


def seed_task_quota() -> None:
    """Lift the default tenant's task quota above this run's reset threshold.

    With the stock quota (100) the board stopped taking tasks about half an hour
    in: every POST /tasks got 429, the queue drained, the run ended, and the
    public container was down until the 90 s health timeout restarted it. The
    task server reads this file when it starts, so it is written before the run.
    """
    path = WORKDIR / ".sdd" / "config" / "tenant_isolation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {"tenants": {DEFAULT_TENANT: {"quota": {"max_tasks": MAX_TASKS + QUOTA_HEADROOM}}}}
    path.write_text(json.dumps(state), encoding="utf-8")


def seed_approvals(now: float) -> None:
    root = WORKDIR / ".sdd" / "runtime" / "approvals"
    root.mkdir(parents=True, exist_ok=True)
    for i, spec in enumerate(APPROVALS):
        approval_id = f"demo-approval-{i + 1}"
        record = {
            "id": approval_id,
            "session_id": f"{spec['agent_role']}-demo{i + 1:02d}",
            "agent_role": spec["agent_role"],
            "tool_name": spec["tool_name"],
            "tool_args": spec["tool_args"],
            "created_at": now - 120 * (i + 1),
            # Visitors cannot resolve them (read-only), so they stay pending
            # until the next reset.
            "ttl_seconds": RESET_AFTER_S + 3600,
            "nonce": secrets.token_hex(16),
        }
        (root / f"{approval_id}.json").write_text(json.dumps(record), encoding="utf-8")


def seed_costs(now: float) -> None:
    """Two synthetic run files over the last 24 h (forecast needs two)."""
    root = WORKDIR / ".sdd" / "runtime" / "costs"
    root.mkdir(parents=True, exist_ok=True)
    models = [("mock-fast", 0.0000006, 0.0000024), ("mock-deep", 0.000003, 0.000015)]
    roles = ["backend", "qa", "docs", "security", "frontend"]
    for run_index, run_id in enumerate(("demo-history-1", "demo-history-2")):
        usages = []
        for h in range(24):
            for k in range(2):
                model, price_in, price_out = models[(h + k + run_index) % 2]
                tokens_in = 18_000 + 1_700 * ((h * 7 + k * 3 + run_index) % 11)
                tokens_out = 2_200 + 310 * ((h * 5 + k) % 9)
                role = roles[(h + k + run_index) % len(roles)]
                usages.append(
                    {
                        "input_tokens": tokens_in,
                        "output_tokens": tokens_out,
                        "model": model,
                        "cost_usd": round(tokens_in * price_in + tokens_out * price_out, 6),
                        "agent_id": f"{role}-hist{h:02d}{k}",
                        "task_id": f"hist-{run_index}{h:02d}{k}",
                        "tenant_id": "default",
                        "timestamp": now - (24 - h) * 3600 + k * 900 + run_index * 300,
                        "cost_tags": {"role": role, "source": "synthetic"},
                    }
                )
        record = {"run_id": run_id, "budget_usd": 25.0, "usages": usages}
        path = root / f"{run_id}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        os.utime(path, (now - 3600 * (2 - run_index), now - 3600 * (2 - run_index)))


def seed_mission() -> None:
    spec = {
        "mission_id": "payments-hardening",
        "goal": "Harden the payments service before the Q1 traffic peak.",
        "phases": [
            {
                "phase_id": "foundations",
                "name": "Foundations",
                "gate": ["idempotency-keys", "refund-contract-tests"],
                "envelope": "payments-foundations",
                "budget_usd": 12.0,
            },
            {
                "phase_id": "hardening",
                "name": "Hardening",
                "gate": ["webhook-rate-limit", "signing-secret-rotation"],
                "envelope": "payments-hardening",
                "budget_usd": 18.0,
            },
        ],
    }
    spec_path = WORKDIR / "mission.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    result = subprocess.run(
        ["bernstein", "mission", "define", str(spec_path), "--workdir", str(WORKDIR)],
        cwd=WORKDIR,
        capture_output=True,
        text=True,
        timeout=120,
        env=_env(),
    )
    if result.returncode != 0:
        log(f"mission define failed ({result.returncode}): {result.stderr.strip()[-300:]}")


def fleet_config() -> Path:
    path = WORKDIR.parent / "fleet-projects.toml"
    path.write_text(
        f'[[project]]\nname = "payments-service"\npath = "{WORKDIR}"\ntask_server_url = "{BASE}"\n',
        encoding="utf-8",
    )
    return path


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "BERNSTEIN_AUTH_DISABLED": "1",
            "BERNSTEIN_AUTH_TOKEN": TOKEN,
            "BERNSTEIN_READONLY": "1",
            "BERNSTEIN_READONLY_WRITER_TOKEN": TOKEN,
            "BERNSTEIN_ALLOW_MERGE_TO_DEFAULT_BRANCH": "1",
            "BERNSTEIN_MOCK_IDLE_MIN_S": env.get("BERNSTEIN_MOCK_IDLE_MIN_S", "40"),
            "BERNSTEIN_MOCK_IDLE_MAX_S": env.get("BERNSTEIN_MOCK_IDLE_MAX_S", "110"),
            "BERNSTEIN_MOCK_IDLE_COMMIT": "1",
            # A failed agent starts the adapter's spawn cooldown (five minutes);
            # with one adapter that leaves the board without agents for that
            # long, so the demo's agents do not fail.
            "BERNSTEIN_MOCK_FAIL_RATE": env.get("BERNSTEIN_MOCK_FAIL_RATE", "0"),
            "GIT_AUTHOR_NAME": "bernstein-demo",
            "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
            "GIT_COMMITTER_NAME": "bernstein-demo",
            "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        }
    )
    return env


def _call(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def healthy() -> bool:
    try:
        _call("GET", "/health")
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def start_run() -> subprocess.Popen[bytes]:
    """Start ``bernstein run`` (it stays in the foreground) and wait for /health."""
    env = _env()
    env["BERNSTEIN_FLEET_CONFIG"] = str(fleet_config())
    cmd = [
        "bernstein",
        "run",
        "--idle",
        "--auto-approve",
        "--quiet",
        "--wait",
        str(RESET_AFTER_S + RUN_WAIT_GRACE_S),
        "--remote",
        "--port",
        str(PORT),
        "plan.yaml",
    ]
    log("starting: " + " ".join(cmd))
    proc = subprocess.Popen(cmd, cwd=WORKDIR, env=env)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if healthy():
            log("server healthy")
            return proc
        if proc.poll() not in (None, 0):
            raise SystemExit(f"demo: bernstein run exited with {proc.returncode}")
        time.sleep(1)
    raise SystemExit("demo: server did not become healthy")


def stop_run() -> None:
    subprocess.run(["bernstein", "stop"], cwd=WORKDIR, env=_env(), timeout=90, check=False, capture_output=True)


def _tasks() -> list[dict[str, Any]]:
    data = _call("GET", "/tasks")
    if isinstance(data, dict):
        data = data.get("items") or data.get("tasks") or []
    return [t for t in data if isinstance(t, dict)]


def feed(next_index: int) -> tuple[int, int]:
    """Top up the board; return (next pool index, total task count).

    The orchestrator ends a plan run once nothing is open and no agent is
    alive, so one unclaimed task is always kept queued: agents finish at
    random times, and a queued task means the next free slot is filled
    before the run can see an empty board. Throughput stays bounded by the
    plan's ``max_agents``.
    """
    tasks = _tasks()
    queued = sum(1 for t in tasks if t.get("status") == "open")
    if queued < MIN_QUEUED:
        title, role, description = POOL[next_index % len(POOL)]
        _call("POST", "/tasks", {"title": title, "role": role, "description": description, "priority": 2})
        log(f"fed: {title}")
        next_index += 1
    return next_index, len(tasks)


def main() -> int:
    stopping = False

    def _on_term(signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    now = time.time()
    build_project()
    seed_task_quota()
    seed_approvals(now)
    seed_costs(now)
    seed_mission()
    run_proc = start_run()

    def _shutdown() -> None:
        stop_run()
        try:
            run_proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            run_proc.kill()

    started = time.monotonic()
    unhealthy_since: float | None = None
    refused = 0
    next_index = 0
    while not stopping:
        time.sleep(TICK_S)
        if stopping:
            break
        if run_proc.poll() is not None:
            # The run ended on its own (a finished plan, a crash) and nothing
            # serves the board any more: restart now instead of waiting out the
            # unhealthy timeout below.
            log(f"bernstein run exited with {run_proc.returncode}; exiting so the container restarts")
            return 1
        if not healthy():
            unhealthy_since = unhealthy_since or time.monotonic()
            if time.monotonic() - unhealthy_since > 90:
                log("server unhealthy for 90 s; exiting so the container restarts")
                _shutdown()
                return 1
            continue
        unhealthy_since = None
        try:
            next_index, total = feed(next_index)
        except (OSError, ValueError, KeyError) as exc:
            if not isinstance(exc, urllib.error.HTTPError) or exc.code != 429:
                refused = 0
                log(f"feed skipped: {exc}")
                continue
            refused += 1
            log(f"feed refused (HTTP 429), {refused} in a row")
            if refused >= QUOTA_RESET_AFTER:
                log("task quota reached; resetting the board")
                break
            continue
        refused = 0
        if time.monotonic() - started > RESET_AFTER_S or total > MAX_TASKS:
            log(f"reset: uptime {int(time.monotonic() - started)} s, {total} tasks")
            break

    _shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
