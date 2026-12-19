"""Runtime enforcement tests for persisted per-role adapter policy (#6648)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from bernstein.core.models import AgentBackend, AgentSession, ModelConfig
from bernstein.core.router import ModelConfig as RouterModelConfig
from bernstein.core.router import ProviderConfig, Tier, TierAwareRouter
from bernstein.core.spawner import AgentSpawner
from click.testing import CliRunner

from bernstein.adapters.base import RateLimitError
from bernstein.cli.commands.role_adapter_policy_cmd import security_group
from bernstein.core.agents.spawn_analyzer import SpawnAnalyzer
from bernstein.core.agents.spawn_rate_limiter import SpawnRateLimitConfig, SpawnRateLimiter
from bernstein.core.security.role_adapter_policy import (
    ADAPTER_DENY_EVENT_TYPE,
    DEFAULT_POLICY_PATH,
    RoleAdapterDenied,
    RolePolicy,
    RolePolicyConfigError,
    reset_policy,
    save_policy_file,
    set_policy,
)


@pytest.fixture(autouse=True)
def _reset_global_role_policy():
    yield
    reset_policy()


def _write_persisted_policy(workdir: Path, mapping: dict[str, list[str]]) -> Path:
    policy_path = workdir / DEFAULT_POLICY_PATH
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(json.dumps(mapping, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return policy_path


def _read_audit_denials(workdir: Path) -> list[dict[str, Any]]:
    audit_dir = workdir / ".sdd" / "audit"
    if not audit_dir.exists():
        return []
    events: list[dict[str, Any]] = []
    for log_file in sorted(audit_dir.glob("*.jsonl")):
        for line in log_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("event_type") == ADAPTER_DENY_EVENT_TYPE:
                events.append(record)
    return events


def _make_spawner(
    workdir: Path,
    adapter: Any,
    *,
    router: TierAwareRouter | None = None,
    use_worktrees: bool = False,
    backend: AgentBackend = AgentBackend.SUBPROCESS,
    provider_availability: dict[str, Any] | None = None,
    availability_prober: Any = None,
    runtime_bridge: Any = None,
) -> AgentSpawner:
    templates_dir = workdir / "templates" / "roles"
    templates_dir.mkdir(parents=True, exist_ok=True)
    return AgentSpawner(
        adapter,
        templates_dir,
        workdir,
        router=router,
        use_worktrees=use_worktrees,
        default_model="sonnet",
        backend=backend,
        spawn_rate_limiter=SpawnRateLimiter(SpawnRateLimitConfig(max_spawns=100)),
        provider_availability=provider_availability,
        availability_prober=availability_prober,
        runtime_bridge=runtime_bridge,
    )


def test_issue_6648_exact_reproduction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Persisted CLI policy blocks cached forbidden adapter without in-process set_policy()."""
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    res = runner.invoke(
        security_group,
        ["role-adapter-policy", "set", "--role", "docs", "--allow", "codex"],
    )
    assert res.exit_code == 0, res.output
    assert (tmp_path / DEFAULT_POLICY_PATH).is_file()

    qwen_marker = object()
    codex_marker = object()
    spawner = SimpleNamespace(_workdir=Path.cwd(), _adapter_cache={"qwen": qwen_marker, "codex": codex_marker})

    with pytest.raises(RoleAdapterDenied) as excinfo:
        AgentSpawner._get_adapter_by_name(spawner, "qwen", role="docs")  # type: ignore[arg-type]

    assert excinfo.value.role == "docs"
    assert excinfo.value.adapter == "qwen"
    assert excinfo.value.allowed == ("codex",)
    assert AgentSpawner._get_adapter_by_name(spawner, "codex", role="docs") is codex_marker  # type: ignore[arg-type]

    denials = _read_audit_denials(tmp_path)
    assert len(denials) == 1
    assert denials[0]["details"]["role"] == "docs"
    assert denials[0]["details"]["adapter"] == "qwen"
    assert denials[0]["details"]["allowed_adapters"] == ["codex"]


def test_initial_spawn_allows_listed_and_unlisted_roles_and_missing_file(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
) -> None:
    adapter = mock_adapter_factory(pid=101)
    adapter.name.return_value = "claude"
    spawner = _make_spawner(tmp_path, adapter)

    # 1) Missing policy file -> unrestricted
    s1 = spawner.spawn_for_tasks([make_task(id="T-missing", role="docs")])
    assert s1.pid == 101

    # 2) Policy restricts docs to claude -> docs allowed on claude, unlisted backend also allowed
    _write_persisted_policy(tmp_path, {"docs": ["claude"]})
    s2 = spawner.spawn_for_tasks([make_task(id="T-listed", role="docs")])
    s3 = spawner.spawn_for_tasks([make_task(id="T-unlisted", role="backend")])
    assert s2.pid == 101
    assert s3.pid == 101
    assert adapter.spawn.call_count == 3


def test_initial_spawn_denies_forbidden_adapter_before_any_side_effects(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
) -> None:
    _write_persisted_policy(tmp_path, {"docs": ["codex"]})
    qwen_adapter = mock_adapter_factory(pid=202)
    qwen_adapter.name.return_value = "qwen"
    spawner = _make_spawner(tmp_path, qwen_adapter)

    with pytest.raises(RoleAdapterDenied) as excinfo:
        spawner.spawn_for_tasks([make_task(id="T-deny", role="docs")])

    assert excinfo.value.role == "docs"
    assert excinfo.value.adapter == "qwen"
    qwen_adapter.spawn.assert_not_called()
    assert not (tmp_path / ".sdd" / "runtime" / "agent_tokens").exists()
    assert not (tmp_path / ".sdd" / "workspaces").exists()


def test_cached_adapter_cannot_bypass_persisted_policy(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
) -> None:
    _write_persisted_policy(tmp_path, {"docs": ["codex"]})
    qwen_adapter = mock_adapter_factory(pid=303)
    qwen_adapter.name.return_value = "qwen"
    spawner = _make_spawner(tmp_path, qwen_adapter)

    # First spawn as unlisted role "backend" succeeds and leaves "qwen" warm in _adapter_cache.
    backend_session = spawner.spawn_for_tasks([make_task(id="T-ok", role="backend")])
    assert backend_session.pid == 303
    assert "qwen" in spawner._adapter_cache

    # Second spawn as restricted role "docs" must still be denied even though "qwen" is cached.
    with pytest.raises(RoleAdapterDenied):
        spawner.spawn_for_tasks([make_task(id="T-docs", role="docs")])
    assert qwen_adapter.spawn.call_count == 1


def test_router_failover_cannot_switch_to_forbidden_adapter(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
) -> None:
    """When allowed primary adapter rate-limits, router failover to a denied adapter fails closed."""
    _write_persisted_policy(tmp_path, {"docs": ["claude"]})

    router = TierAwareRouter()
    router.register_provider(
        ProviderConfig(
            name="claude",
            models={"sonnet": RouterModelConfig("sonnet", "medium")},
            tier=Tier.STANDARD,
            cost_per_1k_tokens=0.003,
        )
    )
    router.register_provider(
        ProviderConfig(
            name="qwen",
            models={"sonnet": RouterModelConfig("sonnet", "medium")},
            tier=Tier.STANDARD,
            cost_per_1k_tokens=0.001,
        )
    )

    claude_adapter = mock_adapter_factory(pid=1)
    claude_adapter.name.return_value = "claude"
    claude_adapter.spawn.side_effect = RateLimitError("429 Too Many Requests")

    qwen_adapter = mock_adapter_factory(pid=2)
    qwen_adapter.name.return_value = "qwen"

    spawner = _make_spawner(tmp_path, claude_adapter, router=router)
    spawner._adapter_cache["claude"] = claude_adapter
    spawner._adapter_cache["qwen"] = qwen_adapter

    task = make_task(id="T-failover", role="docs")
    task.cli = "claude"

    with pytest.raises(RoleAdapterDenied) as excinfo:
        spawner.spawn_for_tasks([task])

    assert excinfo.value.role == "docs"
    assert excinfo.value.adapter == "qwen"
    assert claude_adapter.spawn.call_count == 1
    qwen_adapter.spawn.assert_not_called()
    assert router.state.providers["claude"].available is True


def test_provider_availability_fallback_chain_cannot_bypass_policy(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
) -> None:
    """Health-probed fallback chains must still obey persisted role-adapter policy."""
    from bernstein.core.routing.provider_availability import ProbeResult

    _write_persisted_policy(tmp_path, {"docs": ["claude"]})
    availability_cfg = {
        "probes_enabled": True,
        "roles": {
            "docs": {
                "chain": [
                    {"adapter": "claude", "model": "sonnet"},
                    {"adapter": "qwen", "model": "qwen-coder"},
                ],
            }
        },
    }

    def _prober(element: Any) -> ProbeResult:
        healthy = element.adapter == "qwen"
        return ProbeResult(
            adapter=element.adapter,
            healthy=healthy,
            probe_kind="binary_path",
            detail="ok" if healthy else "down",
            checked_at=1.0,
        )

    claude_adapter = mock_adapter_factory(pid=11)
    claude_adapter.name.return_value = "claude"
    qwen_adapter = mock_adapter_factory(pid=12)
    qwen_adapter.name.return_value = "qwen"

    spawner = _make_spawner(
        tmp_path,
        claude_adapter,
        provider_availability=availability_cfg,
        availability_prober=_prober,
    )
    spawner._adapter_cache["qwen"] = qwen_adapter

    with pytest.raises(RoleAdapterDenied) as excinfo:
        spawner.spawn_for_tasks([make_task(id="T-avail", role="docs")])

    assert excinfo.value.adapter == "qwen"
    qwen_adapter.spawn.assert_not_called()


def test_spawn_for_resume_enforces_persisted_policy_and_corrupt_policy(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
) -> None:
    preserved = tmp_path / "preserved_wt"
    preserved.mkdir(parents=True)

    qwen_adapter = mock_adapter_factory(pid=404)
    qwen_adapter.name.return_value = "qwen"
    spawner = _make_spawner(tmp_path, qwen_adapter)
    fake_owner = MagicMock()
    fake_owner.owns.return_value = True
    spawner._worktree_managers[tmp_path.resolve()] = fake_owner

    # 1) Denied adapter on resume refuses before touching preserved worktree or spawning
    _write_persisted_policy(tmp_path, {"docs": ["claude"]})
    with pytest.raises(RoleAdapterDenied) as excinfo:
        spawner.spawn_for_resume(
            [make_task(id="T-resume-deny", role="docs")],
            worktree_path=preserved,
            changed_files=["README.md"],
        )
    assert excinfo.value.role == "docs"
    assert excinfo.value.adapter == "qwen"
    fake_owner.adopt.assert_not_called()
    qwen_adapter.spawn.assert_not_called()

    # 2) Corrupt persisted policy on resume fails closed
    (tmp_path / DEFAULT_POLICY_PATH).write_text('{"docs": "qwen"}', encoding="utf-8")
    with pytest.raises(RolePolicyConfigError):
        spawner.spawn_for_resume(
            [make_task(id="T-resume-corrupt", role="docs")],
            worktree_path=preserved,
            changed_files=["README.md"],
        )
    fake_owner.adopt.assert_not_called()
    qwen_adapter.spawn.assert_not_called()

    # 3) Updating policy to allow "qwen" lets resume proceed
    _write_persisted_policy(tmp_path, {"docs": ["qwen"]})
    fake_owner.adopt.return_value = preserved
    fake_owner.repo_root = tmp_path.resolve()
    resumed = spawner.spawn_for_resume(
        [make_task(id="T-resume-ok", role="docs")],
        worktree_path=preserved,
        changed_files=["README.md"],
    )
    assert resumed.pid == 404
    assert qwen_adapter.spawn.call_count == 1


def test_policy_updated_on_disk_between_spawns_takes_effect_immediately(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
) -> None:
    """Editing the persisted policy file mid-run takes effect on the very next spawn."""
    policy_path = tmp_path / DEFAULT_POLICY_PATH
    runner = CliRunner()
    runner.invoke(
        security_group,
        [
            "role-adapter-policy",
            "set",
            "--role",
            "docs",
            "--allow",
            "claude",
            "--allow",
            "qwen",
            "--policy-file",
            str(policy_path),
        ],
    )

    qwen_adapter = mock_adapter_factory(pid=501)
    qwen_adapter.name.return_value = "qwen"
    claude_adapter = mock_adapter_factory(pid=502)
    claude_adapter.name.return_value = "claude"
    spawner = _make_spawner(tmp_path, qwen_adapter)
    spawner._adapter_cache["claude"] = claude_adapter

    # Spawn 1: qwen is allowed and cached
    first = spawner.spawn_for_tasks([make_task(id="T-1", role="docs")])
    assert first.pid == 501

    # Tighten policy on disk to allow only claude
    tighten = runner.invoke(
        security_group,
        [
            "role-adapter-policy",
            "set",
            "--role",
            "docs",
            "--allow",
            "claude",
            "--policy-file",
            str(policy_path),
        ],
    )
    assert tighten.exit_code == 0, tighten.output

    # Spawn 2 on the same spawner instance: qwen is immediately denied
    with pytest.raises(RoleAdapterDenied):
        spawner.spawn_for_tasks([make_task(id="T-2", role="docs")])
    assert qwen_adapter.spawn.call_count == 1

    # Spawn 3 with task.cli="claude": allowed
    t3 = make_task(id="T-3", role="docs")
    t3.cli = "claude"
    third = spawner.spawn_for_tasks([t3])
    assert third.pid == 502


@pytest.mark.parametrize("corrupt_payload", ["{invalid", '{"docs": "codex"}', "[]", '{"docs": [123]}'])
def test_corrupt_persisted_policy_refuses_spawn_for_tasks_fail_closed(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
    corrupt_payload: str,
) -> None:
    policy_path = tmp_path / DEFAULT_POLICY_PATH
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(corrupt_payload, encoding="utf-8")

    adapter = mock_adapter_factory(pid=600)
    adapter.name.return_value = "codex"
    spawner = _make_spawner(tmp_path, adapter)

    with pytest.raises(RolePolicyConfigError) as excinfo:
        spawner.spawn_for_tasks([make_task(id="T-corrupt", role="docs")])

    assert isinstance(excinfo.value, RoleAdapterDenied)
    adapter.spawn.assert_not_called()
    denials = _read_audit_denials(tmp_path)
    assert len(denials) == 1
    assert "invalid persisted policy" in denials[0]["details"]["reason"]


def test_container_sandbox_bridge_and_in_process_paths_enforce_policy(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
) -> None:
    _write_persisted_policy(tmp_path, {"docs": ["claude"]})

    qwen_adapter = mock_adapter_factory(pid=700)
    qwen_adapter.name.return_value = "qwen"
    spawner = _make_spawner(tmp_path, qwen_adapter)
    session = AgentSession(
        id="docs-1234",
        role="docs",
        task_ids=["T-iso"],
        model_config=ModelConfig(model="sonnet", effort="medium"),
        status="starting",
    )

    # 1) Direct _spawn_in_container call
    spawner._container_mgr = MagicMock()
    with pytest.raises(RoleAdapterDenied):
        spawner._spawn_in_container(
            session_id=session.id,
            prompt="hello",
            spawn_cwd=tmp_path,
            model_config=session.model_config,
            mcp_config=None,
            session=session,
            adapter=qwen_adapter,
        )
    spawner._container_mgr.spawn_in_container.assert_not_called()
    spawner._container_mgr = None

    # 2) Direct _spawn_in_sandbox call
    spawner._sandbox = MagicMock()
    with pytest.raises(RoleAdapterDenied):
        spawner._spawn_in_sandbox(
            session_id=session.id,
            prompt="hello",
            spawn_cwd=tmp_path,
            model_config=session.model_config,
            mcp_config=None,
            session=session,
            adapter=qwen_adapter,
        )
    spawner._sandbox = None

    # 3) Direct _spawn_via_sandbox_session call
    spawner._sandbox_session = MagicMock()
    with pytest.raises(RoleAdapterDenied):
        spawner._spawn_via_sandbox_session(
            session_id=session.id,
            prompt="hello",
            spawn_cwd=tmp_path,
            model_config=session.model_config,
            mcp_config=None,
            session=session,
            adapter=qwen_adapter,
        )
    spawner._sandbox_session = None

    # 4) Runtime bridge dispatch
    bridge = MagicMock()
    bridge.name.return_value = "openclaw"
    bridge.config = SimpleNamespace(extra={"fallback_to_local": True})
    bridge_spawner = _make_spawner(tmp_path, qwen_adapter, runtime_bridge=bridge)
    with pytest.raises(RoleAdapterDenied):
        bridge_spawner.spawn_for_tasks([make_task(id="T-bridge", role="docs")])
    bridge.spawn.assert_not_called()

    # 5) In-process backend wrapping forbidden qwen adapter even when task.cli names allowed claude
    claude_adapter = mock_adapter_factory(pid=701)
    claude_adapter.name.return_value = "claude"
    in_proc_spawner = _make_spawner(tmp_path, qwen_adapter, backend=AgentBackend.IN_PROCESS)
    in_proc_spawner._adapter_cache["claude"] = claude_adapter
    task = make_task(id="T-inproc", role="docs")
    task.cli = "claude"
    with pytest.raises(RoleAdapterDenied) as excinfo:
        in_proc_spawner.spawn_for_tasks([task])
    assert excinfo.value.adapter == "qwen"
    qwen_adapter.spawn.assert_not_called()


def test_persisted_and_in_process_policies_compose_by_intersection(tmp_path: Path) -> None:
    save_policy_file(RolePolicy(per_role_allowlists={"docs": ("claude", "codex")}), tmp_path / DEFAULT_POLICY_PATH)
    set_policy(RolePolicy(per_role_allowlists={"docs": ("codex", "aider")}))

    marker = object()
    spawner = SimpleNamespace(
        _workdir=tmp_path,
        _adapter_cache={"claude": marker, "codex": marker, "aider": marker},
    )

    assert AgentSpawner._get_adapter_by_name(spawner, "codex", role="docs") is marker  # type: ignore[arg-type]
    with pytest.raises(RoleAdapterDenied):
        AgentSpawner._get_adapter_by_name(spawner, "claude", role="docs")  # type: ignore[arg-type]
    with pytest.raises(RoleAdapterDenied):
        AgentSpawner._get_adapter_by_name(spawner, "aider", role="docs")  # type: ignore[arg-type]


def test_warm_pool_slot_lifecycle_cost_anomaly_ordering_resume_and_bridge_fallback(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1/S3/S4/S6 regression: warm-pool single release vs post-handoff protection, cost hook, bridge fallback."""
    from bernstein.core.agents.spawner_core import BridgeError

    # 1. S3: Preflight denial never invokes _notify_cost_anomaly_spawn.
    _write_persisted_policy(tmp_path, {"docs": ["claude"]})
    qwen_adapter = mock_adapter_factory(pid=801)
    qwen_adapter.name.return_value = "qwen"
    spawner_cost = _make_spawner(tmp_path, qwen_adapter)
    cost_spy = MagicMock()
    monkeypatch.setattr(spawner_cost, "_notify_cost_anomaly_spawn", cost_spy)
    with pytest.raises(RoleAdapterDenied):
        spawner_cost.spawn_for_tasks([make_task(id="T-no-cost", role="docs")])
    cost_spy.assert_not_called()

    # 2. B1 (a): Warm-pool slot is released ONCE when primary rate-limits and router fails over to denied adapter.
    router = TierAwareRouter()
    router.register_provider(
        ProviderConfig(
            name="claude",
            models={"sonnet": RouterModelConfig("sonnet", "medium")},
            tier=Tier.STANDARD,
            cost_per_1k_tokens=0.003,
        )
    )
    router.register_provider(
        ProviderConfig(
            name="qwen",
            models={"sonnet": RouterModelConfig("sonnet", "medium")},
            tier=Tier.STANDARD,
            cost_per_1k_tokens=0.001,
        )
    )
    claude_rl = mock_adapter_factory(pid=802)
    claude_rl.name.return_value = "claude"
    claude_rl.spawn.side_effect = RateLimitError("429")
    spawner_wp = _make_spawner(tmp_path, claude_rl, router=router, use_worktrees=True)
    spawner_wp._worktree_mgr = MagicMock()
    spawner_wp._adapter_cache["claude"] = claude_rl
    spawner_wp._adapter_cache["qwen"] = qwen_adapter

    from bernstein.core.agents.warm_pool import PoolSlot, WarmPool, WarmPoolConfig

    slot_wt_1 = tmp_path / "warm_slot_1"
    slot_wt_1.mkdir()
    real_pool = WarmPool(WarmPoolConfig(max_slots=1))
    real_pool.add_slot(PoolSlot(slot_id="slot-1", role="docs", worktree_path=str(slot_wt_1), created_at=1000.0))
    release_spy = MagicMock(wraps=real_pool.release_slot)
    monkeypatch.setattr(real_pool, "release_slot", release_spy)
    spawner_wp._warm_pool = real_pool

    task_wp = make_task(id="T-wp-deny", role="docs")
    task_wp.cli = "claude"
    with pytest.raises(RoleAdapterDenied):
        spawner_wp.spawn_for_tasks([task_wp])
    release_spy.assert_called_once_with("slot-1")
    assert real_pool.stats()["claimed"] == 0
    assert real_pool.stats()["expired"] == 1
    assert spawner_wp._warm_pool_entries == {}

    # 3. B1 (b): Post-spawn plugin exception after live PID handoff MUST NOT return the live slot to WarmPool!
    claude_ok = mock_adapter_factory(pid=803)
    claude_ok.name.return_value = "claude"
    spawner_live = _make_spawner(tmp_path, claude_ok, use_worktrees=True)
    spawner_live._worktree_mgr = MagicMock()
    slot_wt_live = tmp_path / "warm_slot_live"
    slot_wt_live.mkdir()
    live_pool = WarmPool(WarmPoolConfig(max_slots=1))
    live_pool.add_slot(PoolSlot(slot_id="slot-live", role="docs", worktree_path=str(slot_wt_live), created_at=1000.0))
    live_release_spy = MagicMock(wraps=live_pool.release_slot)
    monkeypatch.setattr(live_pool, "release_slot", live_release_spy)
    spawner_live._warm_pool = live_pool

    boom_pm = MagicMock()
    boom_pm.fire_agent_spawned.side_effect = RuntimeError("plugin hook boom")
    monkeypatch.setattr("bernstein.core.agents.spawner_core.get_plugin_manager", lambda: boom_pm)
    with pytest.raises(RuntimeError, match="plugin hook boom"):
        spawner_live.spawn_for_tasks([make_task(id="T-live-hook", role="docs")])
    live_release_spy.assert_not_called()
    assert live_pool.stats()["claimed"] == 1
    assert len(spawner_live._warm_pool_entries) == 1
    monkeypatch.undo()

    # 4. S4: Distinct in-process adapter cannot inherit primary _adapter_registry_name ("claude").
    _write_persisted_policy(tmp_path, {"docs": ["claude"]})
    claude_primary = mock_adapter_factory(pid=804)
    claude_primary.name.return_value = "claude"
    spawner_distinct = _make_spawner(tmp_path, claude_primary, backend=AgentBackend.IN_PROCESS)
    spawner_distinct._adapter_registry_name = "claude"
    assert spawner_distinct._in_process is not None
    spawner_distinct._in_process._adapter = qwen_adapter
    with pytest.raises(RoleAdapterDenied) as distinct_exc:
        spawner_distinct.spawn_for_tasks([make_task(id="T-distinct-inproc", role="docs")])
    assert distinct_exc.value.adapter == "qwen"

    # 5. S6 (bridge fallback_to_local): Allowed bridge ("openclaw") raises BridgeError -> denied local ("qwen") blocked.
    _write_persisted_policy(tmp_path, {"docs": ["openclaw"]})
    bridge = MagicMock()
    bridge.name.return_value = "openclaw"
    bridge.config = SimpleNamespace(extra={"fallback_to_local": True})
    bridge_spawner = _make_spawner(tmp_path, qwen_adapter, runtime_bridge=bridge)
    monkeypatch.setattr(
        bridge_spawner,
        "_spawn_via_runtime_bridge",
        MagicMock(side_effect=BridgeError("bridge down", agent_id="x")),
    )
    with pytest.raises(RoleAdapterDenied) as fb_exc:
        bridge_spawner.spawn_for_tasks([make_task(id="T-bridge-fb", role="docs")])
    assert fb_exc.value.adapter == "qwen"
    qwen_adapter.spawn.assert_not_called()

    # 6. S6 (resume ignores looser policy inside preserved worktree):
    _write_persisted_policy(tmp_path, {"docs": ["claude"]})
    preserved_wt = tmp_path / "preserved_looser"
    _write_persisted_policy(preserved_wt, {"docs": ["claude", "qwen"]})
    resume_spawner = _make_spawner(tmp_path, qwen_adapter)
    with pytest.raises(RoleAdapterDenied):
        resume_spawner.spawn_for_resume(
            [make_task(id="T-resume-looser-wt", role="docs")],
            worktree_path=preserved_wt,
            changed_files=[],
        )
    qwen_adapter.spawn.assert_not_called()


def test_spawn_analyzer_classifies_role_adapter_denied_as_non_transient(make_task: Any) -> None:
    analyzer = SpawnAnalyzer()
    err = RoleAdapterDenied("docs", "qwen", allowed=("codex",))
    analysis = analyzer.analyze(err, make_task(role="docs"))
    assert analysis.error_type == "role_adapter_denied"
    assert analysis.is_transient is False
    assert analysis.recommended_action == "abort"
    assert analyzer.should_retry([analysis]) == (False, 0.0)


def test_blue_green_symlinked_sdd_spawns_without_policy_and_enforces_with_policy(
    tmp_path: Path,
    make_task: Any,
    mock_adapter_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I1 + I2 end-to-end regression: BlueGreenDeployment symlinked .sdd allows default spawn and enforces persisted policy."""
    import sys

    if sys.platform == "win32":
        pytest.skip("BlueGreenDeployment uses POSIX directory symlinks")

    from bernstein.core.orchestration.blue_green import BlueGreenConfig, BlueGreenDeployment

    bg = BlueGreenDeployment(BlueGreenConfig(), tmp_path)
    bg.prepare_green("4.0.3")
    assert (tmp_path / ".sdd").is_symlink()

    qwen_adapter = mock_adapter_factory(pid=901)
    qwen_adapter.name.return_value = "qwen"
    claude_adapter = mock_adapter_factory(pid=902)
    claude_adapter.name.return_value = "claude"
    spawner = _make_spawner(tmp_path, qwen_adapter)
    spawner._adapter_cache["claude"] = claude_adapter

    # 1) No policy file behind symlinked .sdd -> spawn succeeds (matches v4.0.2 default).
    s_default = spawner.spawn_for_tasks([make_task(id="T-bg-default", role="docs")])
    assert s_default.pid == 901

    # 2) Policy written via CLI behind symlinked .sdd -> runtime denies qwen, allows claude, and CLI agrees.
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    set_res = runner.invoke(
        security_group,
        ["role-adapter-policy", "set", "--role", "docs", "--allow", "claude"],
    )
    assert set_res.exit_code == 0, set_res.output

    with pytest.raises(RoleAdapterDenied):
        spawner.spawn_for_tasks([make_task(id="T-bg-deny", role="docs")])
    assert qwen_adapter.spawn.call_count == 1

    cli_deny = runner.invoke(
        security_group,
        ["role-adapter-policy", "test", "--role", "docs", "--adapter", "qwen"],
    )
    assert cli_deny.exit_code == 1

    t_ok = make_task(id="T-bg-allow", role="docs")
    t_ok.cli = "claude"
    s_allowed = spawner.spawn_for_tasks([t_ok])
    assert s_allowed.pid == 902


def test_bare_object_new_spawner_still_enforces_persisted_policy_and_nested_json_aborts(
    tmp_path: Path,
    make_task: Any,
) -> None:
    """N7 + N1 regression: bare object.__new__(AgentSpawner) fixture is still denied before rate-limiter/launch."""
    _write_persisted_policy(tmp_path, {"backend": ["codex"]})

    bare: Any = object.__new__(AgentSpawner)
    bare._workdir = tmp_path
    bare._policy_hook_registry = None
    bare._templates_dir = tmp_path / "templates"
    bare._default_model = "sonnet"
    bare._role_model_policy = {}
    bare._shutdown_event = None
    bare._agent_failure_timestamps = {}
    bare._adapter = SimpleNamespace(name=lambda: "claude", is_rate_limited=lambda: False)
    bare._adapter_health = SimpleNamespace(is_healthy=lambda _name: True)
    bare._preflight_posture_drift = lambda: None
    bare._apply_provider_availability = lambda _role, _task, policy: policy
    bare._resolve_routing = lambda _tasks, model, _policy, _provider: (model, None, "fixture routing")
    bare._spawn_rate_limiter = MagicMock()

    with pytest.raises(RoleAdapterDenied) as excinfo:
        bare.spawn_for_tasks([make_task(id="T-bare-deny", role="backend")])
    assert excinfo.value.role == "backend"
    assert excinfo.value.adapter == "claude"
    bare._spawn_rate_limiter.acquire.assert_not_called()

    # Deeply nested JSON at persisted policy path raises RolePolicyConfigError and classifies as abort in SpawnAnalyzer.
    (tmp_path / DEFAULT_POLICY_PATH).write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
    with pytest.raises(RolePolicyConfigError) as nested_exc:
        bare.spawn_for_tasks([make_task(id="T-bare-nested", role="backend")])
    analysis = SpawnAnalyzer().analyze(nested_exc.value, make_task(role="backend"))
    assert analysis.error_type == "role_adapter_denied"
    assert analysis.is_transient is False
    assert analysis.recommended_action == "abort"
