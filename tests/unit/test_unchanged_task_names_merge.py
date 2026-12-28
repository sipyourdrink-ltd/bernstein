"""The reason for an unchanged task names the merge that may hold its work.

One agent with two tasks has one branch: merging it for the first task takes the
second task's commits along, and the retries of the second find nothing to do.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import pytest
from bernstein.core.models import AgentSession

from bernstein.core.tasks.unchanged_work import no_change_reason
from tests.unit.test_batch_agent_reap import _Server
from tests.unit.test_batch_agent_reap_worktree import _exit, _git, _merged, _setup
from tests.unit.test_orchestrator import _make_task

if TYPE_CHECKING:
    from pathlib import Path

_SID = "backend-batch"
_OLD_REASON = (
    "Agent backend-2 finished without changing anything: git sees no commits and no edited or new files in its worktree"
)


class _KeepingServer(_Server):
    """Keeps the tasks that are created, as the real server does."""

    created: dict[str, dict[str, Any]]

    def _task(self, task_id: str) -> dict[str, object]:
        return super()._task(task_id) | getattr(self, "created", {}).get(task_id, {})

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/tasks":
            self.created = getattr(self, "created", {})
            task_id = f"R-{len(self.created) + 1}"
            body = json.loads(request.content)
            keep = ("title", "description", "role", "retry_count", "max_retries", "metadata", "meta_messages")
            self.created[task_id] = {key: body[key] for key in keep if body.get(key) is not None}
            self.statuses[task_id] = "open"
            self.writes.append(f"/tasks {request.content.decode()}")
            return httpx.Response(200, json={"id": task_id})
        return super().handler(request)


@pytest.fixture(autouse=True)
def _quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")
    monkeypatch.setattr("tests.unit.test_batch_agent_reap_worktree._Server", _KeepingServer)


def test_retry_and_final_reason_name_the_merge_of_the_sibling(tmp_path: Path) -> None:
    orch, session, adapter, repo, server = _setup(tmp_path)
    assert isinstance(server, _KeepingServer)
    _exit(orch, session, adapter)
    verified: list[str] = []
    for _ in range(60):
        verified += orch.tick().verified
        for task_id in list(getattr(server, "created", {})):
            agent = orch._agents.get(orch._task_to_session.get(task_id, ""))
            if server.statuses[task_id] in ("open", "claimed") and agent is not None and agent.status != "dead":
                # The new agent finds the work on its base and reports done.
                agent.spawn_ts = time.time() - 600
                server.statuses[task_id] = "done"

    assert "two-committed.txt" in _merged(repo)
    merge = _git(repo, "log", "--merges", "--format=%H", f"--grep=agent/{_SID}")
    assert len(merge.split()) == 1
    note = f". Merge {merge[:9]} of agent {_SID}, which also had task T-1, may already contain this work"

    retried = [json.loads(w[7:]) for w in server.writes if w.startswith("/tasks ")]
    assert any(note in message for body in retried for message in body.get("meta_messages", []))
    final = [w for w in server.writes if "Max retries exceeded: Agent" in w and "finished without changing" in w]
    assert final
    assert note in json.loads(final[0].split(" ", 1)[1])["reason"]
    # Named, not accepted: nothing of the second task's lineage ends as done.
    assert verified == ["T-1"]
    assert not [w for w in server.writes if w.startswith(("/tasks/R-", "/tasks/T-2")) and "/close" in w]
    assert {status for task_id, status in server.statuses.items() if task_id != "T-1"} == {"failed"}


@pytest.mark.parametrize(
    ("task_ids", "merge_commit"),
    [
        (["T-2"], "a" * 40),  # the agent had no other task
        (["T-1", "T-2"], ""),  # nothing of the branch was merged
        (["T-1", "T-3"], "a" * 40),  # the merged agent never had this task
    ],
)
def test_reason_is_unchanged_without_a_merge_to_name(task_ids: list[str], merge_commit: str) -> None:
    orch = MagicMock()
    orch._agents = {
        "backend-1": AgentSession(id="backend-1", role="backend", task_ids=task_ids, merge_commit=merge_commit)
    }
    retry = _make_task(id="R-1")
    retry.metadata = {"original_task_id": "T-2", "retry_of": "T-2"}
    session = AgentSession(id="backend-2", role="backend", task_ids=["R-1"])

    assert no_change_reason(orch, retry, session) == _OLD_REASON
