"""Mock CLI adapter for zero-API-key demos and testing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bernstein.adapters.base import DEFAULT_TIMEOUT_SECONDS, HEARTBEAT_DIR_ENV, CLIAdapter, SpawnResult
from bernstein.adapters.env_isolation import build_filtered_env

if TYPE_CHECKING:
    from bernstein.core.models import ModelConfig


def orchestrator_runtime_dir(workdir: Path) -> Path:
    """Return the ``.sdd/runtime`` directory the orchestrator itself reads.

    Adapters derive their paths from the directory they are spawned into, which
    is the agent's worktree, while the orchestrator and the task server read
    heartbeats, token sidecars and logs from the root checkout (issue #4330).
    The orchestrator exports its heartbeat directory as
    :data:`~bernstein.adapters.base.HEARTBEAT_DIR_ENV`; that is authoritative.
    Without it the layout is recognised from the worktree path
    (``<root>/.sdd/worktrees/<session>``), and anything else falls back to the
    directory's own ``.sdd/runtime``.

    Args:
        workdir: Directory the agent is spawned into.

    Returns:
        The runtime directory to write liveness and usage records into.
    """
    heartbeat_dir = os.environ.get(HEARTBEAT_DIR_ENV, "").strip()
    if heartbeat_dir:
        return Path(heartbeat_dir).parent
    if workdir.parent.name == "worktrees" and workdir.parent.parent.name == ".sdd":
        return workdir.parent.parent / "runtime"
    return workdir / ".sdd" / "runtime"


class MockAgentAdapter(CLIAdapter):
    """Simulates an agent without making real API calls.

    Used for demos and testing. Spawns a subprocess that applies
    pre-scripted bug fixes to the demo project and exits successfully.

    In idle mode (``BERNSTEIN_MOCK_IDLE=1``, i.e. ``bernstein run --idle``) the
    agent also behaves like a live session for the web UI and the dashboards:
    it writes heartbeats, a ``.tokens`` usage sidecar with synthetic counts and
    a readable activity log while it "works". No model is called and no key is
    read; the figures are invented and the log says so.
    """

    # Default model when no operator-pinned model reaches this adapter. Read by
    # the spawner to substitute Claude cascade tier names (opus/sonnet/haiku)
    # for this non-Claude adapter. Without it the spawn-time model gate refuses
    # to spawn a Claude tier on the mock adapter, so ``bernstein demo`` fails
    # every task (issue #2799). The mock ignores the model at runtime; the name
    # only has to be a non-Claude-tier placeholder the gate can coerce to.
    default_model = "mock"

    def spawn(
        self,
        *,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        task_scope: str = "medium",
        budget_multiplier: float = 1.0,
        system_addendum: str = "",
        multimodal_context: Any | None = None,
        task_id: str = "",
        task_title: str = "",
        task_titles: list[str] | None = None,
    ) -> SpawnResult:
        """Spawn a mock agent subprocess that applies demo changes.

        Args:
            prompt: Agent task description (unused for identity).
            workdir: Project root directory.
            model_config: Model configuration (unused for mock).
            session_id: Unique session identifier.
            mcp_config: MCP configuration (unused for mock).
            task_id: The real task identifier, threaded through to the adapter
                to avoid prompt-based identity matching (issue #3629).
            task_title: The unique task title, used to determine which fix to apply.

        Returns:
            SpawnResult with mock process PID and log path.
        """
        self.refuse_multimodal_if_needed(multimodal_context)
        log_path = workdir / ".sdd" / "runtime" / f"agent-{session_id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        script_content = self._build_mock_script()
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".py",
            delete=False,
            dir=workdir / ".sdd" / "runtime",
            encoding="utf-8",
        ) as tmp:
            tmp.write(script_content)
            tmp.flush()
            script_path = tmp.name

        resolved_titles = list(task_titles) if task_titles else ([task_title] if task_title else [])
        # Where an idle-mode agent leaves the records the orchestrator and the
        # task server read. They live under the root checkout, not under the
        # worktree the process runs in; ``log_path`` stays where the
        # orchestrator has always found the evidence it parses.
        runtime_dir = orchestrator_runtime_dir(workdir)
        heartbeat_dir = os.environ.get(HEARTBEAT_DIR_ENV, "").strip()
        task_info = json.dumps(
            {
                "workdir": str(workdir),
                "log_path": str(log_path),
                "task_id": task_id,
                "task_title": task_title,
                "task_titles": resolved_titles,
                "session_id": session_id,
                "heartbeat_path": str(
                    (Path(heartbeat_dir) if heartbeat_dir else runtime_dir / "heartbeats") / f"{session_id}.json"
                ),
                "tokens_path": str(runtime_dir / f"{session_id}.tokens"),
                "display_log_path": str(runtime_dir / f"{session_id}.log"),
            }
        )

        cmd = [
            sys.executable,
            script_path,
            task_info,
        ]

        env = build_filtered_env(
            [
                "BERNSTEIN_MOCK_IDLE",
                "BERNSTEIN_MOCK_IDLE_MIN_S",
                "BERNSTEIN_MOCK_IDLE_MAX_S",
                "BERNSTEIN_MOCK_IDLE_STEP_S",
                "BERNSTEIN_MOCK_IDLE_COMMIT",
                "BERNSTEIN_MOCK_FAIL_RATE",
            ]
        )
        proc = subprocess.Popen(
            cmd,
            cwd=str(workdir),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        result = SpawnResult(pid=proc.pid, log_path=log_path, proc=proc)
        if timeout_seconds > 0:
            result.timeout_timer = self._start_timeout_watchdog(proc.pid, timeout_seconds, session_id)
        return result

    def name(self) -> str:
        """Return adapter name."""
        return "mock"

    @staticmethod
    def agent_script_source() -> str:
        """The mock agent's program text, for callers that own their own spawn.

        :meth:`spawn` builds the environment and starts the process itself,
        which is right for the orchestrator and wrong for a caller whose whole
        job is owning those two things - the volunteer runner has to start the
        process under its own wall-clock cap with an environment derived from a
        sandbox profile, so it needs the program rather than a running process.

        Exposed rather than duplicated so a zero-key volunteer run exercises
        the same agent the rest of the suite does instead of a lookalike that
        can drift away from it.

        Returns:
            Python source for the mock agent worker.
        """
        return MockAgentAdapter._build_mock_script()

    @staticmethod
    def _build_mock_script() -> str:
        """Build a Python script that simulates agent bug-fix work.

        Returns:
            Python script source code (written to a temp file and executed).
        """
        return r'''#!/usr/bin/env python3
"""Mock agent worker that simulates bug-fix task completion."""
import json
import math
import os
import random
import re
import sys
import time
from pathlib import Path


def write_log(path: Path, message: str) -> None:
    """Append message to log file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(f"{time.time()} {message}\n")


def record_modified(log_path: Path, rel_path: str) -> None:
    """Write the completion-evidence line the orchestrator parses."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a") as f:
        f.write(f"Modified: {rel_path}\n")


def commit_fix(workdir: Path, log_path: Path, message: str, rel_path: str) -> None:
    """Commit exactly the fixed file on the worktree branch."""
    import subprocess

    git = [
        "git",
        "-c",
        "user.name=bernstein-mock-agent",
        "-c",
        "user.email=mock-agent@bernstein.invalid",
    ]
    try:
        subprocess.run([*git, "add", "--", rel_path], cwd=workdir, check=True, capture_output=True, timeout=30)
        subprocess.run(
            [*git, "commit", "-m", message, "--", rel_path],
            cwd=workdir,
            check=True,
            capture_output=True,
            timeout=30,
        )
        write_log(log_path, f"Committed fix: {message}")
    except Exception as exc:
        write_log(log_path, f"⚠ commit skipped: {exc}")


def fix_off_by_one(workdir: Path, log_path: Path) -> str | None:
    """Fix ITEMS[n] -> ITEMS[n - 1] off-by-one in app.py."""
    app_file = workdir / "app.py"
    if not app_file.exists():
        return None
    content = app_file.read_text()
    fixed = content.replace(
        "return jsonify({\"id\": n, \"item\": ITEMS[n]})  # off-by-one",
        (
            "if n < 1 or n > len(ITEMS):\n"
            "        from flask import abort\n"
            "        abort(404)\n"
            "    return jsonify({\"id\": n, \"item\": ITEMS[n - 1]})"
        ),
    )
    if fixed != content:
        app_file.write_text(fixed)
        write_log(log_path, "✓ Fixed off-by-one: ITEMS[n] → ITEMS[n - 1] + bounds check")
        return "app.py"
    return None


def fix_missing_import(workdir: Path, log_path: Path) -> str | None:
    """Add 'request' to the flask import line in app.py."""
    app_file = workdir / "app.py"
    if not app_file.exists():
        return None
    content = app_file.read_text()
    old_import = "from flask import Flask, jsonify  # BUG 2: 'request' is missing from this import"
    new_import = "from flask import Flask, jsonify, request"
    fixed = content
    if old_import in content:
        fixed = fixed.replace(old_import, new_import)
        fixed = fixed.replace(
            "    msg = request.args.get(\"msg\", \"\")  # type: ignore[name-defined]  # noqa: F821",
            "    msg = request.args.get(\"msg\", \"\")",
        )
    elif "from flask import Flask, jsonify" in content and "request" not in content.split("\n")[1]:
        fixed = fixed.replace(
            "from flask import Flask, jsonify",
            "from flask import Flask, jsonify, request",
            1,
        )
    if fixed != content:
        app_file.write_text(fixed)
        write_log(log_path, "✓ Fixed missing import: added 'request' to flask imports")
        return "app.py"
    return None


def fix_health_status(workdir: Path, log_path: Path) -> str | None:
    """Remove incorrect HTTP 201 status from health endpoint in app.py."""
    app_file = workdir / "app.py"
    if not app_file.exists():
        return None
    content = app_file.read_text()
    old_line = '    return jsonify({"status": "healthy", "version": "1.0.0"}), 201  # type: ignore[return-value]'
    new_line = '    return jsonify({"status": "healthy", "version": "1.0.0"})'
    fixed = content.replace(old_line, new_line)
    if fixed != content:
        app_file.write_text(fixed)
        write_log(log_path, "✓ Fixed health status code: 201 → 200")
        return "app.py"
    return None


def fix_broken_test(workdir: Path, log_path: Path) -> str | None:
    """Fix the wrong status_code assertion in tests/test_app.py."""
    test_file = workdir / "tests" / "test_app.py"
    if not test_file.exists():
        return None
    content = test_file.read_text()
    fixed = content.replace(
        "assert resp.status_code == 404  # wrong - should be 200",
        "assert resp.status_code == 200",
    ).replace(
        "assert resp.status_code == 404  # wrong: should be 200",
        "assert resp.status_code == 200",
    )
    fixed = fixed.replace(
        '\n    BUG 4: asserts 404 instead of 200.\n    ',
        '\n    ',
    )
    if fixed != content:
        test_file.write_text(fixed)
        write_log(log_path, "✓ Fixed broken test: status_code 404 → 200")
        return "tests/test_app.py"
    return None


def fix_todo_input_validation(workdir: Path, log_path: Path) -> str | None:
    """Add JSON and title validation to create_todo in the Flask TODO demo."""
    import re

    app_file = workdir / "app.py"
    if not app_file.exists():
        return None
    content = app_file.read_text()
    pattern = re.compile(
        r"(def create_todo\(\)(?: -> object)?:\n)"
        r"    data = request\.get_json\(\)\n"
        r'    todo = \{"id": store\.next_id, "title": data\["title"\], "done": False\}\n'
    )
    replacement = (
        r"\1"
        "    data = request.get_json(silent=True)\n"
        "    if not isinstance(data, dict):\n"
        '        return jsonify({"error": "invalid JSON"}), 400\n'
        '    title = data.get("title")\n'
        "    if not isinstance(title, str) or not title.strip():\n"
        '        return jsonify({"error": "title is required"}), 400\n'
        '    todo = {"id": store.next_id, "title": title.strip(), "done": False}\n'
    )
    fixed, count = pattern.subn(replacement, content, count=1)
    if count and fixed != content:
        app_file.write_text(fixed)
        write_log(log_path, "✓ Added input validation to create_todo in app.py")
        return "app.py"
    return None


def fix_todo_error_handling(workdir: Path, log_path: Path) -> str | None:
    """Add 404 error handling to update_todo and delete_todo in the Flask TODO demo."""
    import re

    app_file = workdir / "app.py"
    if not app_file.exists():
        return None
    content = app_file.read_text()
    fixed = re.sub(
        r"(def update_todo\(todo_id: int\)(?: -> object)?:\n)"
        r"    todo = store\.items\[todo_id\]\n",
        (
            r"\1"
            "    todo = store.items.get(todo_id)\n"
            "    if todo is None:\n"
            '        return jsonify({"error": "not found"}), 404\n'
        ),
        content,
        count=1,
    )
    fixed = re.sub(
        r"(def delete_todo\(todo_id: int\)(?: -> object)?:\n)"
        r"    del store\.items\[todo_id\]\n",
        (
            r"\1"
            "    if todo_id not in store.items:\n"
            '        return jsonify({"error": "not found"}), 404\n'
            "    del store.items[todo_id]\n"
        ),
        fixed,
        count=1,
    )
    if fixed != content:
        app_file.write_text(fixed)
        write_log(log_path, "✓ Added 404 error handling to update_todo and delete_todo in app.py")
        return "app.py"
    return None


def fix_todo_write_tests(workdir: Path, log_path: Path) -> str | None:
    """Write pytest suite for the Flask TODO API demo."""
    tests_dir = workdir / "tests"
    tests_dir.mkdir(exist_ok=True)
    test_file = tests_dir / "test_api.py"
    test_file.write_text(
        '"""Pytest suite for the Flask TODO API demo."""\n\n'
        "from __future__ import annotations\n\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        "import pytest\n\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "from app import app, store\n\n\n"
        "@pytest.fixture(autouse=True)\n"
        "def reset_store():\n"
        "    store.items.clear()\n"
        "    store.next_id = 1\n\n\n"
        "@pytest.fixture\n"
        "def client():\n"
        '    app.config["TESTING"] = True\n'
        "    with app.test_client() as c:\n"
        "        yield c\n\n\n"
        "def test_list_todos_returns_200_list(client):\n"
        '    resp = client.get("/todos")\n'
        "    assert resp.status_code == 200\n"
        "    assert resp.get_json() == []\n\n\n"
        "def test_create_todo_valid_returns_201(client):\n"
        '    resp = client.post("/todos", json={"title": "Ship release"})\n'
        "    assert resp.status_code == 201\n"
        '    assert resp.get_json()["title"] == "Ship release"\n\n\n'
        "def test_create_todo_missing_title_returns_400(client):\n"
        '    resp = client.post("/todos", json={})\n'
        "    assert resp.status_code == 400\n\n\n"
        "def test_update_missing_todo_returns_404(client):\n"
        '    resp = client.patch("/todos/999", json={"done": True})\n'
        "    assert resp.status_code == 404\n\n\n"
        "def test_delete_missing_todo_returns_404(client):\n"
        '    resp = client.delete("/todos/999")\n'
        "    assert resp.status_code == 404\n"
    )
    write_log(log_path, "✓ Created pytest suite at tests/test_api.py")
    return "tests/test_api.py"


# What an idle agent reports while it "works". Synthetic: no model is called.
# The totals stay far below the orchestrator's runaway threshold (50k tokens
# with no file change) and grow linearly enough that the growth monitor never
# reads them as quadratic.
USAGE_IN_RANGE = (21_000, 38_000)
USAGE_OUT_RANGE = (2_300, 4_400)
# Illustrative rates (USD per 1M tokens) behind the ``cost_usd`` on each usage
# record: a mid-tier model's list prices, which put a task at about 10-18 cents.
# Nothing is spent. The run ledger ignores the field and prices the tokens from
# the session's model, which for this adapter is the unpriced placeholder
# "mock", so a simulated figure never reaches a budget.
USAGE_USD_PER_1M_IN = 3.0
USAGE_USD_PER_1M_OUT = 15.0
PHASES = (("planning", 0.0), ("implementing", 0.15), ("testing", 0.62), ("finalizing", 0.88))
TEXT_SUFFIXES = {".py", ".md", ".ts", ".tsx", ".js", ".toml", ".yaml", ".yml", ".json", ".txt"}
SKIPPED_TOP_LEVEL = ("notes/", ".sdd/", ".github/", ".git/")


def append_line(path: Path | None, line: str) -> None:
    """Append one line to a best-effort log; a log that cannot be written is not an error."""
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


class AgentLog:
    """The agent's log: the orchestrator's copy plus the copy the web UI tails.

    ``primary`` is the file the orchestrator parses for completion evidence.
    ``display`` is ``.sdd/runtime/<session>.log`` under the root checkout, the
    one file the task server serves at ``/agents/<id>/logs`` and
    ``/agents/<id>/stream``; it carries activity lines only, so it reads like a
    session log rather than like bookkeeping.
    """

    def __init__(self, primary: Path, display: Path | None = None) -> None:
        self.primary = primary
        self.display = display

    def note(self, message: str) -> None:
        """Bookkeeping for the orchestrator's copy only."""
        write_log(self.primary, message)

    def show(self, line: str) -> None:
        """One activity line, in both copies."""
        write_log(self.primary, line)
        append_line(self.display, line)

    def evidence(self, rel_path: str) -> None:
        """The completion-evidence line, in both copies."""
        record_modified(self.primary, rel_path)
        append_line(self.display, f"Modified: {rel_path}")


class Telemetry:
    """Heartbeat file and token sidecar of a session that is working.

    Both are written where the orchestrator reads them (the root checkout's
    ``.sdd/runtime``), not into the agent's worktree.
    """

    def __init__(self, heartbeat_path: Path | None, tokens_path: Path | None, total_in: int, total_out: int) -> None:
        self.heartbeat_path = heartbeat_path
        self.tokens_path = tokens_path
        self.total_in = total_in
        self.total_out = total_out
        self.sent_in = 0
        self.sent_out = 0

    def beat(self, progress: float, message: str, files_changed: int, current_file: str) -> None:
        """Refresh the heartbeat file (atomically, so a reader never sees half of it)."""
        if self.heartbeat_path is None:
            return
        phase = [name for name, start in PHASES if progress >= start][-1]
        record = {
            "timestamp": time.time(),
            "status": "working",
            "phase": phase,
            "progress_pct": int(progress * 100),
            "files_changed": files_changed,
            "current_file": current_file,
            "message": message,
        }
        tmp = self.heartbeat_path.with_name(self.heartbeat_path.name + ".tmp")
        try:
            self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(record), encoding="utf-8")
            os.replace(tmp, self.heartbeat_path)
        except OSError:
            pass

    @staticmethod
    def _cumulative(total: int, progress: float) -> int:
        """Tokens spent so far: linear in *progress* with a gentle ripple, exactly *total* at the end."""
        if progress >= 1.0:
            return total
        shaped = progress + 0.03 * math.sin(7.0 * progress) * (1.0 - progress)
        return int(total * min(max(shaped, 0.0), 1.0))

    def usage(self, progress: float) -> None:
        """Append the usage since the last call: the sidecar's ``{ts, in, out}`` plus an illustrative ``cost_usd``."""
        if self.tokens_path is None:
            return
        spent_in = max(self._cumulative(self.total_in, progress), self.sent_in)
        spent_out = max(self._cumulative(self.total_out, progress), self.sent_out)
        delta_in = spent_in - self.sent_in
        delta_out = spent_out - self.sent_out
        if delta_in == 0 and delta_out == 0:
            return
        cost_usd = (delta_in * USAGE_USD_PER_1M_IN + delta_out * USAGE_USD_PER_1M_OUT) / 1_000_000
        record = {"ts": time.time(), "in": delta_in, "out": delta_out, "cost_usd": round(cost_usd, 6)}
        append_line(self.tokens_path, json.dumps(record))
        self.sent_in = spent_in
        self.sent_out = spent_out


def tracked_files(workdir: Path) -> list[str]:
    """Text files the project tracks, for the activity log to name."""
    import subprocess

    try:
        out = subprocess.run(
            ["git", "ls-files"], cwd=workdir, capture_output=True, text=True, timeout=10, check=True
        ).stdout
    except Exception:
        return []
    names = [
        n
        for n in out.splitlines()
        if n and not n.startswith(SKIPPED_TOP_LEVEL) and Path(n).suffix in TEXT_SUFFIXES
    ]
    return names[:60]


def count_lines(workdir: Path, rel_path: str, rng: random.Random) -> int:
    """Line count of a project file (a plausible number when it cannot be read)."""
    try:
        return len((workdir / rel_path).read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return rng.randint(40, 220)


def activity_script(workdir: Path, task_title: str, rng: random.Random) -> list[tuple[float, str]]:
    """The lines the agent "writes" as it works, each with the progress at which it appears.

    The file names are the project's own tracked files. The wording avoids the
    words the orchestrator's log scan treats as trouble (errors, failures,
    time-outs, rate limits).
    """
    files = tracked_files(workdir)
    first = files[rng.randrange(len(files))] if files else "README.md"
    others = [name for name in files if name != first]
    second = others[rng.randrange(len(others))] if others else first
    words = [w for w in re.findall(r"[A-Za-z]{5,}", task_title) if w.lower() not in {"which", "where", "their"}]
    term = words[rng.randrange(len(words))].lower() if words else "todo"
    passed = rng.randint(6, 24)
    return [
        (0.00, "mock agent · simulated work, no model is called"),
        (0.03, f"PLAN · {task_title or 'task'}"),
        (0.07, f'tool_call · read_file("{first}")'),
        (0.11, f"tool_result · {count_lines(workdir, first, rng)} lines"),
        (0.18, f'tool_call · grep("{term}")'),
        (0.23, f"tool_result · {rng.randint(2, 11)} matches in {rng.randint(1, 4)} files"),
        (0.30, "PLAN · step 2/3 · draft the change"),
        (0.38, f'tool_call · read_file("{second}")'),
        (0.43, f"tool_result · {count_lines(workdir, second, rng)} lines"),
        (0.64, "tool_call · pytest -q"),
        (0.84, f"PASS · pytest · {passed} passed in {rng.uniform(0.8, 3.4):.1f}s"),
        (0.90, "PLAN · step 3/3 · record the result"),
    ]


def _int_env(key: str, default: int, log: AgentLog) -> int:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.note(f"idle: WARN bad {key}={raw!r}; using default {default}")
        return default


def _float_env(key: str, default: float, log: AgentLog, *, invalid_default: float | None = None) -> float:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        fallback = default if invalid_default is None else invalid_default
        log.note(f"idle: WARN bad {key}={raw!r}; using default {fallback}")
        return fallback


def _optional_path(task_info: dict, key: str) -> Path | None:
    raw = task_info.get(key)
    return Path(raw) if isinstance(raw, str) and raw else None


def _idle_mode(log: AgentLog, task_info: dict, commit_note: tuple[Path, str, str] | None = None) -> None:
    """Work for a randomized interval like a live session, optionally fail at the end.

    While it sleeps the agent heartbeats, accrues synthetic token usage in the
    ``.tokens`` sidecar and writes activity lines, so the dashboards show a
    running session instead of a silent process. The wall-clock length is the
    same ``BERNSTEIN_MOCK_IDLE_MIN_S`` .. ``MAX_S`` draw as before.

    ``commit_note`` is ``(workdir, task_id, task_title)`` when
    BERNSTEIN_MOCK_IDLE_COMMIT=1; a successful run then commits a note file.
    """
    lo = max(0, _int_env("BERNSTEIN_MOCK_IDLE_MIN_S", 15, log))
    hi = max(0, _int_env("BERNSTEIN_MOCK_IDLE_MAX_S", 120, log))
    if hi < lo:
        lo, hi = hi, lo
    fail_rate = _float_env("BERNSTEIN_MOCK_FAIL_RATE", 0.05, log, invalid_default=0.0)
    step_s = max(0.05, _float_env("BERNSTEIN_MOCK_IDLE_STEP_S", 3.0, log))
    will_fail = random.random() < fail_rate
    sleep_s = random.randint(lo, hi) if hi > 0 else 0

    log.note(f"idle: sleeping {sleep_s}s (will_fail={will_fail})")
    workdir = Path(task_info.get("workdir") or ".")
    task_title = str(task_info.get("task_title") or "")
    rng = random.Random(f"{task_info.get('session_id', '')}:{task_info.get('task_id', '')}")
    telemetry = Telemetry(
        _optional_path(task_info, "heartbeat_path"),
        _optional_path(task_info, "tokens_path"),
        rng.randint(*USAGE_IN_RANGE),
        rng.randint(*USAGE_OUT_RANGE),
    )
    script = activity_script(workdir, task_title, rng)
    message = "starting"
    current_file = ""
    started = time.monotonic()
    while True:
        elapsed = time.monotonic() - started
        progress = 1.0 if sleep_s <= 0 else min(1.0, elapsed / sleep_s)
        while script and script[0][0] <= progress:
            _, line = script.pop(0)
            log.show(line)
            message = line
            if line.startswith("tool_call · read_file("):
                current_file = line.split('"')[1]
        telemetry.beat(progress, message, 0, current_file)
        telemetry.usage(progress)
        if progress >= 1.0:
            break
        time.sleep(min(step_s, max(0.0, sleep_s - elapsed)))
    if will_fail:
        log.note("idle: simulated failure - exiting non-zero")
        sys.exit(1)
    if commit_note is not None:
        _idle_commit_note(log, *commit_note)
        telemetry.beat(1.0, "committed the result", 1, "")
    log.note("idle: completed")
    append_line(log.display, "done · mock agent finished")


def _idle_commit_note(log: AgentLog, workdir: Path, task_id: str, task_title: str) -> None:
    """Commit one small note file so an idle task leaves a real, mergeable diff.

    Opt-in via BERNSTEIN_MOCK_IDLE_COMMIT=1 (the live UI demo): the diff,
    files-changed and merge views then have content, and the task completes as
    real work instead of an empty clean exit. The note is synthetic text built
    from the task title; no model is called.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", task_title.lower()).strip("-")[:48] or "task"
    rel_path = f"notes/{slug}-{task_id[:8] or 'task'}.md"
    target = workdir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"# {task_title or task_id}\n\n"
        f"- task: `{task_id}`\n"
        "- agent: mock adapter (idle mode, no model call)\n"
        f"- finished: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n",
        encoding="utf-8",
    )
    message = f"mock: {task_title or task_id}"[:72]
    log.show(f'tool_call · write_file("{rel_path}")')
    commit_fix(workdir, log.primary, message, rel_path)
    log.show(f'tool_call · git commit -m "{message}"')
    log.evidence(rel_path)


def main():
    """Main entry point."""
    task_info = json.loads(sys.argv[1])
    workdir = Path(task_info["workdir"])
    task_id = task_info.get("task_id", "unknown")
    task_title = task_info.get("task_title", "")
    log_path = Path(task_info["log_path"])

    # Write the real task_id to the log so the reaper can attribute evidence
    # without parsing prompt text (issue #3629).
    write_log(log_path, f"TaskID: {task_id}")

    if os.environ.get("BERNSTEIN_MOCK_IDLE") == "1":
        commit_note = None
        if os.environ.get("BERNSTEIN_MOCK_IDLE_COMMIT") == "1":
            commit_note = (workdir, str(task_id), str(task_title))
        display_log = _optional_path(task_info, "display_log_path")
        _idle_mode(AgentLog(log_path, display_log), task_info, commit_note)
        return

    time.sleep(1.5)

    # Determine which fixes to apply based on the exact task title(s)
    # rather than fragile prompt substring matching (issue #3629).
    raw_titles = task_info.get("task_titles")
    titles = [str(t) for t in raw_titles if t] if isinstance(raw_titles, list) and raw_titles else [task_title]

    handlers = {
        "off_by_one": fix_off_by_one,
        "missing_import": fix_missing_import,
        "health_status": fix_health_status,
        "broken_test": fix_broken_test,
        "todo_input_validation": fix_todo_input_validation,
        "todo_error_handling": fix_todo_error_handling,
        "todo_write_tests": fix_todo_write_tests,
    }

    for current_title in titles:
        title_lower = current_title.lower()
        fix_name = "unknown"
        if "off-by-one" in title_lower:
            fix_name = "off_by_one"
        elif "missing" in title_lower and "import" in title_lower:
            fix_name = "missing_import"
        elif "health" in title_lower:
            fix_name = "health_status"
        elif "broken" in title_lower or "assertion" in title_lower:
            fix_name = "broken_test"
        elif "input validation" in title_lower:
            fix_name = "todo_input_validation"
        elif "404" in title_lower or "error handling" in title_lower:
            fix_name = "todo_error_handling"
        elif "pytest" in title_lower or "test suite" in title_lower:
            fix_name = "todo_write_tests"

        handler = handlers.get(fix_name)
        if handler is None:
            write_log(log_path, f"Unknown task title: {current_title} - no-op")
            continue

        modified = handler(workdir, log_path)
        if modified is not None:
            commit_fix(workdir, log_path, f"demo: {fix_name.replace('_', ' ')}", modified)
            record_modified(log_path, modified)

    time.sleep(0.5)
    write_log(log_path, "Mock agent completed successfully")


if __name__ == "__main__":
    main()
'''
