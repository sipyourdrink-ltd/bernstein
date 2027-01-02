"""A node that finished inside a layer keeps its checkpoint when a sibling is interrupted."""

from collections import Counter
from pathlib import Path

import pytest

from bernstein.core.workflows import workflow_runner as wr
from bernstein.core.workflows.workflow_spec import WorkflowNode, WorkflowSpec


class Interrupted(Exception):
    pass


def manifest() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "mid-layer",
            "description": "Two nodes share one ready layer",
            "nodes": [{"id": "fast", "command": "fast"}, {"id": "slow", "command": "slow"}],
        }
    )


def install_execute(monkeypatch: pytest.MonkeyPatch, ran: Counter[str], *, interrupt: str | None) -> None:
    def execute(_runner: wr.WorkflowRunner, node: WorkflowNode, **_kwargs: object) -> wr.NodeExecution:
        ran[node.id] += 1
        if node.id == interrupt:
            raise Interrupted()
        return wr.NodeExecution(node_id=node.id, status=wr.NodeStatus.SUCCESS, exit_code=0)

    monkeypatch.setattr(wr.WorkflowRunner, "_execute_node", execute)


@pytest.mark.parametrize("method", ["run", "resume"])
def test_finished_layer_node_survives_a_sibling_interrupt(tmp_path: Path, monkeypatch, method: str) -> None:
    ran: Counter[str] = Counter()
    spec = manifest()
    install_execute(monkeypatch, ran, interrupt="slow")

    with pytest.raises(Interrupted):
        wr.WorkflowRunner(workdir=tmp_path, max_parallel=2).run(spec, run_id="partial")

    assert ran == {"fast": 1, "slow": 1}
    assert wr.load_node_state(tmp_path, "partial", "fast")["status"] == wr.NodeStatus.SUCCESS.value

    install_execute(monkeypatch, ran, interrupt=None)
    result = getattr(wr.WorkflowRunner(workdir=tmp_path, max_parallel=2), method)(spec, run_id="partial")

    assert result.succeeded
    assert ran == {"fast": 1, "slow": 2}
