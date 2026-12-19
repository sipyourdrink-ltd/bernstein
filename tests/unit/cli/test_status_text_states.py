"""Human CLI states remain readable without color or Unicode status glyphs."""

from __future__ import annotations

import copy
import io
import json
import re
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from rich.console import Console

from bernstein.cli.commands import status_cmd
from bernstein.cli.ui import make_console


@pytest.fixture()
def status_payload() -> dict[str, Any]:
    states = ("open", "claimed", "in_progress", "done", "failed", "blocked", "cancelled", "refused")
    tasks = [
        {"id": f"task-{state}", "title": f"Report {state}", "role": "analyst", "status": state, "priority": 2}
        for state in states
    ]
    tasks[5]["title"] = "Await [bold]sample[/bold] approval with a complete title beyond forty-eight columns"
    return {
        "summary": {"total": len(tasks), "done": 1, "in_progress": 1, "failed": 1, "refused": 1},
        "tasks": {"count": len(tasks), "items": tasks},
        "agents": {
            "count": 1,
            "items": [{"id": "sample-agent", "role": "analyst", "model": "sample-model", "status": "working"}],
        },
        "alerts": [{"level": "warning", "message": "Sample approval pending", "detail": "Local fixture"}],
    }


@pytest.fixture()
def status_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_payload: dict[str, Any]) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setenv("COLUMNS", "48")
    monkeypatch.setattr(status_cmd, "server_get", lambda *_args, **_kwargs: copy.deepcopy(status_payload))
    monkeypatch.setattr(status_cmd, "collect_rate_limit_snapshots", lambda: [])
    monkeypatch.setattr(status_cmd, "_supervisor_status_summary", lambda _workdir: {})
    monkeypatch.setattr(status_cmd, "_supervisor_summary_line", lambda _workdir: None)


@pytest.mark.parametrize("color_args", [[], ["--no-color"]])
def test_plain_status_preserves_states_alerts_and_literal_titles(
    status_command: None, status_payload: dict[str, Any], color_args: list[str]
) -> None:
    result = CliRunner().invoke(status_cmd.status, [*color_args, "--mode", "expert"])

    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output
    assert "WARNING Sample approval pending: Local fixture" in result.output
    for task in status_payload["tasks"]["items"]:
        assert f"[{task['status']}]" in result.output
        assert task["title"] in result.output
    assert "working" in result.output
    assert "sample-model" in result.output


def test_plain_status_keeps_standard_view_focused(status_command: None) -> None:
    result = CliRunner().invoke(status_cmd.status, ["--no-color", "--mode", "standard"])

    assert result.exit_code == 0, result.output
    assert "[failed]" in result.output
    assert "[blocked]" in result.output
    assert "Report done" not in result.output


def test_no_color_flag_also_disables_the_banner_on_a_color_terminal(
    status_command: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "xterm-256color")
    banner = io.StringIO()
    monkeypatch.setattr(
        "bernstein.cli.helpers.console", Console(file=banner, force_terminal=True, color_system="standard")
    )

    result = CliRunner().invoke(status_cmd.status, ["--no-color"])

    assert result.exit_code == 0, result.output
    assert "\x1b" not in banner.getvalue() + result.output


def test_status_json_keeps_original_states_and_fields(status_command: None, status_payload: dict[str, Any]) -> None:
    result = CliRunner().invoke(status_cmd.status, ["--json", "--no-color"])

    assert result.exit_code == 0, result.output
    parsed = json.loads(result.output)
    for key in ("summary", "tasks", "agents", "alerts"):
        assert parsed[key] == status_payload[key]


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
@pytest.mark.parametrize("second_ok", [True, False])
def test_doctor_rows_name_each_result_without_color(
    monkeypatch: pytest.MonkeyPatch, encoding: str, second_ok: bool
) -> None:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors="strict", write_through=True)
    console = make_console(no_color=True, file=stream)
    console.width = 120
    monkeypatch.setattr(status_cmd, "console", console)
    checks = [
        {"name": "Sample Alpha", "ok": True, "detail": "Synthetic observation", "fix": ""},
        {"name": "Sample Beta", "ok": second_ok, "detail": "Synthetic observation", "fix": ""},
    ]

    if second_ok:
        status_cmd._doctor_render_table(checks, False, [], [])
    else:
        with pytest.raises(SystemExit) as exc:
            status_cmd._doctor_render_table(checks, False, [], [])
        assert exc.value.code == 1

    stream.flush()
    output = raw.getvalue().decode(encoding)
    assert "\x1b" not in output
    alpha = next(line for line in output.splitlines() if "Sample Alpha" in line)
    beta = next(line for line in output.splitlines() if "Sample Beta" in line)
    assert re.search(r"\bPASS\b", alpha)
    assert re.search(r"\bPASS\b" if second_ok else r"\bFAIL\b", beta)
    assert ("All checks passed." if second_ok else "1 issue(s) found.") in output
