"""POST /webhooks/github push events are governed by triggers.yaml (#4545).

`triggers.yaml` promises rule-governed event handling - cooldowns, dedup,
glob filters - but the production `POST /webhooks/github` route built its QA
verification task directly, bypassing `TriggerManager` entirely. A cooldown
or dedup rule authored for `source: github_push` was silently ignored.

These tests drive the real HTTP route with signed fixture push events, not
`TriggerManager.evaluate()` called directly, so they prove the gate is wired
into production task creation rather than just implemented in isolation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from bernstein.core.orchestration.trigger_manager import TriggerManager
from bernstein.core.server import create_app

_WEBHOOK_SECRET = "gh-push-governance-secret"


def _sign(body: bytes, secret: str = _WEBHOOK_SECRET) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _push_body(
    *,
    ref: str = "refs/heads/main",
    after: str = "abc123def456",
    sender: str = "alice",
    message: str = "fix: tidy up",
) -> bytes:
    payload: dict[str, Any] = {
        "ref": ref,
        "after": after,
        "commits": [{"id": after, "message": message, "added": [], "modified": ["src/app.py"], "removed": []}],
        "repository": {"full_name": "acme/widgets"},
        "sender": {"login": sender},
    }
    return json.dumps(payload).encode()


@pytest.fixture()
def sdd_dir(tmp_path: Path) -> Path:
    return tmp_path / ".sdd"


@pytest.fixture()
def app(sdd_dir: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", _WEBHOOK_SECRET)
    jsonl_path = sdd_dir / "tasks" / "tasks.jsonl"
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    return create_app(jsonl_path=jsonl_path)


@pytest.fixture()
async def client(app) -> AsyncClient:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _write_triggers_config(sdd_dir: Path, *, cooldown_s: int = 300, branch: str = "main") -> None:
    config = {
        "triggers": [
            {
                "name": "push-cooldown",
                "source": "github_push",
                "enabled": True,
                "filters": {"branches": [branch]},
                "conditions": {"cooldown_s": cooldown_s},
                "task": {"title": "Governed push task"},
            },
        ],
    }
    config_path = sdd_dir / "config" / "triggers.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.dump(config))


async def _post_push(client: AsyncClient, **kw: Any) -> Any:
    body = _push_body(**kw)
    headers = {"x-hub-signature-256": _sign(body), "x-github-event": "push"}
    return await client.post("/webhooks/github", content=body, headers=headers)


@pytest.mark.anyio
async def test_cooldown_rule_suppresses_second_push_within_window(client: AsyncClient, sdd_dir: Path) -> None:
    """AC1: a cooldown rule on github_push suppresses the second push in-window."""
    _write_triggers_config(sdd_dir, cooldown_s=300)

    first = await _post_push(client, after="sha-one")
    assert first.status_code == 200
    assert first.json()["tasks_created"] == 1

    second = await _post_push(client, after="sha-two")
    assert second.status_code == 200
    body = second.json()
    assert body["tasks_created"] == 0
    assert "cooldown" in body["skipped_reason"]


@pytest.mark.anyio
async def test_suppressed_fire_is_recorded_in_history(
    client: AsyncClient, sdd_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A suppressed push is visible in history without restarting the cooldown."""
    from types import SimpleNamespace

    from bernstein.core.orchestration import trigger_manager

    _write_triggers_config(sdd_dir, cooldown_s=300)
    now = 1_800_000_000.0
    monkeypatch.setattr(trigger_manager, "time", SimpleNamespace(time=lambda: now))

    first = await _post_push(client, after="sha-one")
    assert first.json()["tasks_created"] == 1
    task_id = first.json()["task_ids"][0]

    history = TriggerManager(sdd_dir).get_fire_history()
    assert len(history) == 1
    assert history[0]["trigger_name"] == "push-cooldown"
    assert history[0]["source"] == "github_push"
    assert history[0]["task_id"] == task_id

    now += 200
    second = await _post_push(client, after="sha-two")
    assert second.json()["tasks_created"] == 0
    history = TriggerManager(sdd_dir).get_fire_history()
    assert [(row["task_id"], row["produced"]) for row in history] == [(task_id, True), ("", False)]
    assert history[1]["trigger_name"] == "push-cooldown"
    assert history[1]["source"] == "github_push"
    assert "suppressed: cooldown" in history[1]["event_summary"]

    now += 101
    third = await _post_push(client, after="sha-three")
    assert third.json()["tasks_created"] == 1


@pytest.mark.anyio
async def test_dedup_rule_applies_to_github_push_route(client: AsyncClient, sdd_dir: Path) -> None:
    """A redelivered push (identical branch+sha - the GitHub redelivery case)
    is deduplicated rather than creating a second task."""
    _write_triggers_config(sdd_dir, cooldown_s=0)

    first = await _post_push(client, after="same-sha")
    assert first.json()["tasks_created"] == 1

    replay = await _post_push(client, after="same-sha")
    body = replay.json()
    assert body["tasks_created"] == 0
    assert body["skipped_reason"] == "trigger_suppressed (push-cooldown: deduplicated)"
    first_fire, suppression = TriggerManager(sdd_dir).get_fire_history()
    assert suppression["produced"] is False
    assert suppression["dedup_key"] == first_fire["dedup_key"]
    assert "suppressed: deduplicated" in suppression["event_summary"]


@pytest.mark.anyio
@pytest.mark.parametrize(("pattern", "matches"), [("src/**/*.py", True), ("docs/**", False)])
async def test_push_path_glob_scopes_dedup(client: AsyncClient, sdd_dir: Path, pattern: str, matches: bool) -> None:
    config = sdd_dir / "config" / "triggers.yaml"
    config.parent.mkdir(parents=True)
    rule = {"name": "push-files", "source": "github_push", "filters": {"paths": [pattern]}}
    config.write_text(yaml.safe_dump({"triggers": [rule]}), encoding="utf-8")

    first = await _post_push(client)
    assert first.json()["tasks_created"] == 1
    replay = await _post_push(client)
    if matches:
        assert replay.json()["tasks_created"] == 0
        assert "deduplicated" in replay.json()["skipped_reason"]
    else:
        assert replay.json()["tasks_created"] == 1
        assert TriggerManager(sdd_dir).get_fire_history() == []


@pytest.mark.anyio
async def test_routes_without_rules_config_are_behavior_identical(client: AsyncClient, sdd_dir: Path) -> None:
    """AC2: with no triggers.yaml, every push still creates its task -
    the regression the existing route tests already cover, repeated back
    to back to prove there is no hidden cooldown/dedup gate by default."""
    assert not (sdd_dir / "config" / "triggers.yaml").exists()

    first = await _post_push(client, after="sha-one")
    assert first.status_code == 200
    assert first.json()["tasks_created"] == 1

    second = await _post_push(client, after="sha-two")
    assert second.status_code == 200
    assert second.json()["tasks_created"] == 1

    # Even an identical redelivery is unaffected without a trigger rule.
    replay = await _post_push(client, after="sha-one")
    assert replay.json()["tasks_created"] == 1


@pytest.mark.anyio
async def test_operator_guide_push_rule_only_cools_down_main(client: AsyncClient, sdd_dir: Path) -> None:
    """Run the documented triggers.yaml example through the receiving route."""
    guide = Path(__file__).resolve().parents[2] / "docs" / "operations" / "trigger-sources.md"
    _, marker, example = guide.read_text(encoding="utf-8").partition("```yaml\n# .sdd/config/triggers.yaml\n")
    assert marker, "The operator guide must include the example triggers.yaml"
    policy, fence, _ = example.partition("\n```")
    assert fence, "The example triggers.yaml needs a closing code fence"
    config_path = sdd_dir / "config" / "triggers.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(policy, encoding="utf-8")

    first = await _post_push(client, after="main-first")
    assert first.json()["tasks_created"] == 1
    second = await _post_push(client, after="main-second")
    assert second.json()["tasks_created"] == 0
    assert "cooldown" in second.json()["skipped_reason"]
    other = await _post_push(client, ref="refs/heads/topic", after="topic-first")
    assert other.json()["tasks_created"] == 1


@pytest.mark.anyio
async def test_push_on_unfiltered_branch_is_not_governed(client: AsyncClient, sdd_dir: Path) -> None:
    """A trigger scoped to `branches: [main]` does not gate pushes to other
    branches - `no_filter_match` is not a suppression of the direct task."""
    _write_triggers_config(sdd_dir, cooldown_s=300, branch="main")

    first = await _post_push(client, ref="refs/heads/feature-x", after="sha-one")
    assert first.json()["tasks_created"] == 1
    second = await _post_push(client, ref="refs/heads/feature-x", after="sha-two")
    assert second.json()["tasks_created"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("sender", ["alice", "bernstein[bot]", "github-actions[bot]"])
async def test_push_cooldown_governs_builtin_bot_senders_and_bernstein_commits(
    client: AsyncClient, sdd_dir: Path, sender: str
) -> None:
    """B1 regression on github_push: bot senders and [bernstein] commits do not bypass push cooldown/dedup."""
    _write_triggers_config(sdd_dir, cooldown_s=300, branch="main")

    first = await _post_push(client, after="sha-bot-1", sender=sender, message="fix: format [bernstein]")
    assert first.status_code == 200
    assert first.json()["tasks_created"] == 1

    second = await _post_push(client, after="sha-bot-2", sender=sender, message="fix: lint [bernstein]")
    assert second.status_code == 200
    body = second.json()
    assert body["tasks_created"] == 0
    assert "cooldown" in body["skipped_reason"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "raw_yaml",
    [
        "triggers: {}\n",
        "triggers:\n  - name: push-bad\n    source: github_push\n    conditions:\n      cooldown_s: abc\n",
    ],
)
async def test_push_corrupt_or_bad_type_triggers_yaml_returns_503_not_200_drop(
    client: AsyncClient, sdd_dir: Path, raw_yaml: str
) -> None:
    """N1 regression: corrupt or invalid-typed triggers.yaml returns 503 on push instead of a silent 200 drop."""
    config_path = sdd_dir / "config" / "triggers.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(raw_yaml, encoding="utf-8")

    resp = await _post_push(client, after="sha-corrupt")
    assert resp.status_code == 503
    assert "trigger policy unavailable" in resp.json()["detail"]


@pytest.mark.anyio
async def test_push_gate_does_not_swallow_programming_type_error(
    client: AsyncClient, sdd_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N1 regression: programming TypeError inside gate_direct_task propagates rather than masquerading as 503."""
    _write_triggers_config(sdd_dir, cooldown_s=300, branch="main")

    def buggy_gate(_self: TriggerManager, _event: Any) -> Any:
        raise TypeError("unexpected signature bug")

    monkeypatch.setattr(TriggerManager, "gate_direct_task", buggy_gate)
    resp = await _post_push(client, after="sha-type-err")
    assert resp.status_code == 500
    assert (await client.get("/tasks?status=open")).json() == []
