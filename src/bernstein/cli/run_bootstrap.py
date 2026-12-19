"""Main Click commands and execution bootstrap for Bernstein runs."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import datetime
import json
import logging
import os
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import click
import httpx
import yaml

from bernstein.cli.first_run_guard import handle_first_run_exception
from bernstein.cli.helpers import (
    SDD_DIRS,
    SDD_PID_SPAWNER,
    SERVER_URL,
    adapter_cli_choice,
    auth_headers,
    console,
    find_seed_file,
    persist_server_port,
    print_banner,
    print_startup_banner,
    server_get,
)
from bernstein.cli.run_preflight import (
    _CLI_RUN_EPOCH,
    _abort_if_default_branch_merge_target,
    _abort_if_no_cli_adapter,
    _configure_quality_gate_bypass,
    _emit_preflight_runtime_warnings,
    _estimate_run_preview,
    _finalize_run_output,
    _make_profile_ctx,
    _quiet_bootstrap_console,
    _show_run_summary,
    validate_seed_or_exit,
)
from bernstein.core.cost import estimate_run_cost, model_cost_is_known
from bernstein.core.errors import BernsteinFirstRunError
from bernstein.core.manager_parsing import _resolve_depends_on  # pyright: ignore[reportPrivateUsage]
from bernstein.core.orchestration.process_utils import (
    LIVENESS_ALIVE,
    LIVENESS_GONE,
    LIVENESS_UNKNOWN,
    ORCHESTRATOR_PROCESS_MARKERS,
    WATCHDOG_POLL_S,
    Liveness,
    classify_pidfile_liveness,
)
from bernstein.core.plan_loader import PlanConfig, PlanLoadError, load_plan, load_plan_from_yaml

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Plan helpers
# ---------------------------------------------------------------------------


def _build_synthetic_plan(goal: str, team: list[str] | None = None) -> tuple[Any, list[Any]]:
    """Build a synthetic TaskPlan from a goal for --plan-only or confirmation display.

    Args:
        goal: Project goal string.
        team: Optional list of role names. Defaults to ["manager"].

    Returns:
        Tuple of (TaskPlan, list[Task]).
    """
    from bernstein.core.models import Complexity, Scope, Task
    from bernstein.core.plan_approval import create_plan

    roles = team or ["manager"]
    tasks: list[Task] = [
        Task(
            id=f"planned-{i + 1}",
            title=f"[{role}] {goal[:70]}",
            description=goal,
            role=role,
            priority=i + 1,
            scope=Scope.MEDIUM,
            complexity=Complexity.MEDIUM,
        )
        for i, role in enumerate(roles)
    ]
    plan = create_plan(goal, tasks)
    return plan, tasks


def _resolve_goal_and_team(workdir: Path, goal: str | None, seed_file: str | None) -> tuple[str, list[str] | None]:
    """Resolve the effective goal and team from an inline goal or a seed.

    Shared by ``--plan-only`` and ``--dry-run`` so both preview the same plan
    from the same source and reject the same seeds. When ``goal`` is given it
    wins; otherwise the seed file is parsed (``parse_seed``), which enforces the
    exact validation a real run enforces - so a seed the run would reject (for
    example an unselectable ``cli:``) is rejected during preview too, instead of
    being previewed and then crashing at spawn time (issues #2800, #2807).

    Raises:
        SystemExit: On a missing goal/seed or a seed that fails validation.
    """
    if goal is not None:
        return goal, None

    from bernstein.core.seed import SeedError, parse_seed

    if seed_file is not None:
        seed_path = Path(seed_file)
    else:
        found = find_seed_file()
        if found is None:
            from bernstein.cli.errors import no_seed_or_goal

            no_seed_or_goal().print()
            raise SystemExit(1)
        seed_path = found

    try:
        seed = parse_seed(seed_path)
    except SeedError as exc:
        from bernstein.cli.errors import seed_parse_error

        seed_parse_error(exc).print()
        raise SystemExit(1) from exc

    team = list(seed.team) if seed.team != "auto" else None
    return seed.goal, team


#: Plan-file suffixes parsed as YAML. Both spellings, because a plan is a file
#: somebody writes by hand and the docs show `.yaml`.
_YAML_PLAN_SUFFIXES = (".yaml", ".yml")


def _yaml_plan_goal(content: str) -> str | None:
    """The orchestration goal of a YAML plan, or ``None`` if it carries none.

    Two shapes, because two things are spelled as plans here and
    ``plan_loader`` reads both:

    * a staged plan's ``name``, which :class:`PlanConfig` documents as "short
      plan name used as the orchestration goal";
    * a top-level ``goal``, which ``plan_loader._SEED_SHAPED_KEYS`` treats as
      the mark of a seed config.

    This reads the goal only. ``bernstein run --from-plan`` does not use it for
    YAML: that path goes through :func:`_stage_yaml_from_plan`, which loads the
    stages and steps and refuses a seed-shaped file.

    ``goal`` wins when both are present: it is the more specific statement of
    intent, and a plan carrying both is a seed somebody added stages to.
    """
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    for key in ("goal", "name"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


#: Plan-level settings the run path has no way to apply. ``--from-plan`` refuses
#: a plan that sets one, because running anyway would silently execute a
#: different plan from the one the file describes.
_UNAPPLIED_PLAN_SETTINGS = ("max_agents", "repos", "constraints")


def _stage_yaml_from_plan(plan_path: Path) -> PlanConfig:
    """Validate a YAML ``--from-plan`` file and return its plan-level config.

    The stages and steps are loaded again by the plan-file dispatch that this
    file is then routed to; loading here is what makes a malformed plan, a
    seed-shaped file, or a plan setting something the run cannot honour stop
    the command before anything starts.

    Raises:
        SystemExit: The plan does not load, or sets ``max_agents``, ``repos``
            or ``constraints`` (never applied by ``bernstein run``).
    """
    try:
        config, _tasks = load_plan(plan_path)
    except (PlanLoadError, OSError, TypeError, ValueError, OverflowError) as exc:
        click.echo(f"Failed to load plan file: {exc}", err=True)
        raise SystemExit(1) from exc

    unapplied = [name for name in _UNAPPLIED_PLAN_SETTINGS if getattr(config, name)]
    if unapplied:
        click.echo(
            f"Cannot run {plan_path} with --from-plan: it sets "
            f"{', '.join(unapplied)}, which `bernstein run` does not apply, so the run "
            "would not match the plan. Remove the setting(s) (configure agent count in "
            "bernstein.yaml) and run again.",
            err=True,
        )
        raise SystemExit(1)
    return config


def _load_plan_goal(plan_path: Path) -> str:
    """Extract the goal from a saved plan file (YAML, JSON or markdown).

    Used for the saved-plan formats that carry only a goal: the JSON
    ``PlanStore`` shape and the markdown ``**Goal:**`` line. A YAML plan carries
    stages and steps as well, so ``bernstein run --from-plan plan.yaml`` loads
    it with :func:`_stage_yaml_from_plan` instead of reducing it to this goal.

    Args:
        plan_path: Path to the plan file.

    Returns:
        Goal string extracted from the plan.

    Raises:
        ValueError: If the goal cannot be extracted.
    """
    content = plan_path.read_text()

    # Try JSON first (PlanStore format)
    if plan_path.suffix == ".json":
        with suppress(json.JSONDecodeError):
            data = json.loads(content)
            if isinstance(data, dict) and "goal" in data:
                return str(data["goal"])

    if plan_path.suffix.lower() in _YAML_PLAN_SUFFIXES:
        goal = _yaml_plan_goal(content)
        if goal is not None:
            return goal

    # Fall back to markdown: look for "**Goal:** ..." line
    for line in content.splitlines():
        if line.startswith("**Goal:**"):
            return line.replace("**Goal:**", "").strip()

    raise ValueError(f"Could not extract goal from plan file: {plan_path}")


def _save_plan_markdown(md: str, workdir: Path) -> Path:
    """Save rendered plan markdown to .sdd/runtime/plans/ with a timestamp name.

    Args:
        md: Markdown content to save.
        workdir: Project root directory.

    Returns:
        Path to the saved file.
    """
    plans_dir = workdir / ".sdd" / "runtime" / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    plan_file = plans_dir / f"plan-{ts}.md"
    # The rendered plan always carries the status glyphs the builder emits, so
    # writing at the platform default encoding raises UnicodeEncodeError on a
    # cp1252 locale.
    plan_file.write_text(md, encoding="utf-8")
    return plan_file


def _load_dry_run_tasks(plan_file: Path | None) -> list[Any]:
    """Load tasks for a dry run from a plan file or running server.

    Args:
        plan_file: Optional plan file path.

    Returns:
        List of Task objects.

    Raises:
        SystemExit: On plan load error or server connectivity failure.
    """
    from bernstein.core.models import Task

    if plan_file is not None:
        try:
            _plan_config, tasks = load_plan(plan_file)
            return tasks
        except (PlanLoadError, OSError, TypeError, ValueError, OverflowError) as exc:
            click.echo(f"Plan load error: {exc}", err=True)
            raise SystemExit(1) from exc

    _headers: dict[str, str] = {}
    _token = os.environ.get("BERNSTEIN_AUTH_TOKEN", "")
    if _token:
        _headers["Authorization"] = f"Bearer {_token}"
    try:
        resp = httpx.get(
            "http://127.0.0.1:8052/tasks?status=open",
            headers=_headers,
            timeout=5.0,
        )
        resp.raise_for_status()
        tasks_data = resp.json()
        if not isinstance(tasks_data, list) or not all(isinstance(task, dict) for task in tasks_data):
            raise ValueError("Expected a JSON list of task objects.")
        return [Task.from_dict(task) for task in tasks_data]
    except httpx.ConnectError as err:
        click.echo(
            "Task server not running. Start with `bernstein run` first,\n"
            "or pass a plan file: `bernstein run --dry-run plan.yaml`",
            err=True,
        )
        raise SystemExit(1) from err
    except Exception as exc:
        click.echo(f"Failed to fetch tasks: {exc}", err=True)
        raise SystemExit(1) from exc


def _confirm_run(
    *,
    goal: str | None,
    seed_file: str | None,
    model_override: str | None = None,
    cli_override: str | None = None,
) -> bool:
    """Show confirmation prompt before execution. Returns True to proceed."""
    effective_goal = goal
    team: list[str] | None = None

    _peek_path: Path | None = Path(seed_file) if seed_file is not None else find_seed_file()
    _seed = None
    if _peek_path is not None:
        with suppress(Exception):
            from bernstein.core.seed import parse_seed as _parse_seed

            _seed = _parse_seed(_peek_path)
            if effective_goal is None:
                effective_goal = _seed.goal
            team = list(_seed.team) if _seed.team != "auto" else None

    from bernstein.core.plan_approval import configure_plan_models

    configure_plan_models(
        _seed.role_model_policy if _seed else None,
        default_model=model_override or (_seed.model if _seed else None),
        default_cli=cli_override or (_seed.cli if _seed and _seed.cli != "auto" else None),
    )

    if effective_goal:
        plan_obj, plan_tasks = _build_synthetic_plan(effective_goal, team)
        from bernstein.cli.plan_display import display_plan_and_confirm

        return display_plan_and_confirm(plan_obj, plan_tasks, console=console)

    with suppress(UnicodeDecodeError, EOFError):
        if not click.confirm("\nProceed with execution?", default=True):
            console.print("[dim]Cancelled.[/dim]")
            return False
    return True


# ``--sandbox`` accepts every backend the deterministic selector knows
# about. The list mirrors :data:`bernstein.core.sandbox.selector.DEFAULT_PRECEDENCE`
# plus the cloud backends that ride entry-point registration.
SANDBOX_CHOICES: tuple[str, ...] = (
    "docker",
    "podman",
    "worktree",
    "e2b",
    "modal",
    "daytona",
    "blaxel",
    "runloop",
    "vercel",
    # Opt-in, never auto-selected: mirrors its trailing position in
    # DEFAULT_PRECEDENCE, and it is deliberately absent from
    # SANDBOX_FREE_CHOICES so only an explicit flag reaches it.
    "microvm",
)


# Subset that the selector considers "free" (no per-second cost, no API key
# needed). The CLI only widens consideration to the rest when the operator
# also passes ``--allow-paid``.
SANDBOX_FREE_CHOICES: tuple[str, ...] = ("docker", "podman", "worktree")


def _parse_budget_spec(raw: str | float | None) -> float | None:
    """Parse a budget spec like ``5usd``, ``$5``, or ``5.5`` to a float.

    Returns ``None`` when *raw* is None / blank. Negative values are
    clamped to ``0.0`` (meaning "unlimited" per
    :func:`bernstein.core.cost.cost_tracker.resolve_run_budget_usd`).
    Issue #1320: shared by ``--budget`` and ``--hard-budget``.
    """
    if raw is None:
        return None
    if isinstance(raw, int | float):
        return max(0.0, float(raw))
    s = str(raw).strip().lower()
    if not s:
        return None
    s = s.removesuffix("usd").removesuffix("$").strip()
    s = s.removeprefix("$").strip()
    try:
        v = float(s)
    except ValueError as exc:
        import click

        raise click.BadParameter(
            f"Invalid budget spec: {raw!r}. Use e.g. '5usd', '$5', or '5.0'.",
        ) from exc
    return max(0.0, v)


def _propagate_env_flags(
    *,
    profile: bool,
    workflow: str | None,
    routing: str | None,
    compliance: str | None,
    sandbox: str | None,
    container: bool,
    container_image: str | None,
    two_phase_sandbox: bool,
    quiet: bool,
    task_filter: str | None,
    auto_pr: bool,
    activity_log_path: str | None,
    audit: bool,
    max_cost_usd: float | None = None,
    hard_budget_usd: float | None = None,
    allow_paid: bool = False,
    permission_profile: str | None = None,
    max_blast_radius: float | None = None,
) -> None:
    """Set environment variables so orchestrator subprocesses inherit CLI flags."""
    _flag_map: list[tuple[bool, str]] = [
        (profile, "BERNSTEIN_PROFILE"),
        (two_phase_sandbox, "BERNSTEIN_TWO_PHASE_SANDBOX"),
        (quiet, "BERNSTEIN_QUIET"),
        (auto_pr, "BERNSTEIN_AUTO_PR"),
        (audit, "BERNSTEIN_AUDIT"),
        (allow_paid, "BERNSTEIN_SANDBOX_ALLOW_PAID"),
    ]
    for flag, key in _flag_map:
        if flag:
            os.environ[key] = "1"

    _str_map: list[tuple[str | None, str]] = [
        (workflow, "BERNSTEIN_WORKFLOW"),
        (routing, "BERNSTEIN_ROUTING"),
        (compliance, "BERNSTEIN_COMPLIANCE"),
        (container_image, "BERNSTEIN_CONTAINER_IMAGE"),
        (task_filter, "BERNSTEIN_TASK_FILTER"),
        (activity_log_path, "BERNSTEIN_ACTIVITY_LOG"),
        (permission_profile, "BERNSTEIN_PERMISSION_PROFILE"),
    ]
    for val, key in _str_map:
        if val:
            os.environ[key] = val

    # Per-run budget cap. Off-by-default: only propagated when
    # the operator passes ``--max-cost-usd`` so existing runs are unaffected.
    if max_cost_usd is not None and max_cost_usd > 0.0:
        from bernstein.core.cost_tracker import ENV_MAX_COST_USD

        os.environ[ENV_MAX_COST_USD] = f"{max_cost_usd:.6f}"

    # Hard cap kill switch (issue #1320). Independent of ``--budget`` /
    # ``--max-cost-usd``: when set, the orchestrator halts as soon as
    # cumulative spend reaches this value, no soft-warn ramp.
    if hard_budget_usd is not None and hard_budget_usd > 0.0:
        os.environ["BERNSTEIN_HARD_BUDGET_USD"] = f"{hard_budget_usd:.6f}"

    # Reversibility gate (#1322). Off-by-default: only propagated when
    # the operator passes ``--max-blast-radius`` so existing runs are
    # unaffected. The merge / deploy gate reads this env var and refuses
    # changes whose blast-radius score exceeds the ceiling.
    if max_blast_radius is not None:
        os.environ["BERNSTEIN_MAX_BLAST_RADIUS"] = f"{max_blast_radius:.4f}"

    if sandbox:
        normalized = sandbox.lower()
        # Only the kernel-isolation backends imply ``--container=1``; cloud
        # and worktree backends manage their own environment so we leave
        # the legacy flag alone for them. Issue #3039: the membership test
        # derives from the single runtime declaration instead of repeating
        # the literals, so a newly supported runtime sets this flag too.
        from bernstein.core.security.sandbox import CONTAINER_RUNTIME_NAMES

        if normalized in CONTAINER_RUNTIME_NAMES:
            os.environ["BERNSTEIN_CONTAINER"] = "1"
        os.environ["BERNSTEIN_SANDBOX_RUNTIME"] = normalized
        # Surface the paid-allowed bit so downstream callers (selector,
        # orchestrator) can honour it without re-parsing argv.
        if normalized not in SANDBOX_FREE_CHOICES and not allow_paid:
            from bernstein.cli.errors import BernsteinError

            BernsteinError(
                what=f"Sandbox {normalized!r} requires --allow-paid",
                why="Paid cloud backends are gated behind an explicit opt-in to avoid surprise spend",
                fix="Re-run with --allow-paid, or pick a free backend (worktree, docker, podman)",
            ).print()
            raise SystemExit(2)
    elif container:
        os.environ["BERNSTEIN_CONTAINER"] = "1"


def _install_network_policy(
    *,
    run_profile: str | None,
    allow_network: tuple[str, ...],
) -> None:
    """Install the egress policy for this run and propagate to children.

    Default outside ``--profile airgap`` is unrestricted (back-compat).
    Default inside ``--profile airgap`` is deny-all unless the operator
    overrides with one or more ``--allow-network`` flags.

    Raises:
        NetworkPolicyConfigError: When ``--profile airgap`` is combined
            with ``--allow-network any``. The combination silently
            disables the airgap boundary so we reject it at parse time.
    """
    from bernstein.core.security.network_policy import (
        PROFILE_AIRGAP,
        PROFILE_SOVEREIGN,
        NetworkPolicy,
        NetworkPolicyConfigError,
        install_policy,
    )

    profile_norm = (run_profile or "").strip().lower() or None
    # Sovereign composes the airgap network posture: the same deny-all default
    # and runtime socket guard, plus the residency posture wired up separately
    # in ``_activate_sovereign_profile``. So a network-locked profile is either
    # airgap or sovereign.
    network_locked = profile_norm in {PROFILE_AIRGAP, PROFILE_SOVEREIGN}
    if network_locked:
        for spec in allow_network:
            if spec.strip().lower() == "any":
                raise NetworkPolicyConfigError(
                    f"--profile {profile_norm} is incompatible with --allow-network any: "
                    "explicit allow-list entries (host, host:port, or CIDR) are required, "
                    "or omit --allow-network to keep the deny-all default.",
                )
    if allow_network:
        policy = NetworkPolicy.from_specs(allow_network)
    elif network_locked:
        policy = NetworkPolicy.deny_all()
    else:
        policy = NetworkPolicy.allow_all()
    # Under sovereign, install the airgap network profile mode so every airgap
    # network behaviour (deny-all default, doctor airgap, socket guard) fires;
    # the dedicated sovereign marker distinguishes the superset. Both markers go
    # in through one call so the process never observes a half-set pair.
    is_sovereign = profile_norm == PROFILE_SOVEREIGN
    network_profile = PROFILE_AIRGAP if is_sovereign else profile_norm
    install_policy(policy, profile=network_profile, sovereign=is_sovereign)

    # Under a network-locked profile, also patch socket.socket.connect so an
    # un-declared outbound dial cannot bypass the per-adapter check.
    # Outside these profiles the guard self-disables (returns False) so the
    # call is safe to issue unconditionally.
    if network_locked:
        from bernstein.core.security.socket_guard import install_runtime_socket_guard

        install_runtime_socket_guard()


def _sovereign_config_snapshot(*, run_profile: str | None, workdir: Path) -> dict[str, Any] | None:
    """Load the sovereign config snapshot once, failing closed if unreadable.

    Returning a single snapshot that both the network-policy install and the
    attestation consume removes the window where the file could change between
    two independent reads and leave the attestation describing a posture the
    runtime never installed.

    Returns:
        The parsed snapshot under ``--profile sovereign``, else ``None``.

    Raises:
        SystemExit: When the sovereign config is missing or unreadable.
    """
    from bernstein.core.security.network_policy import PROFILE_SOVEREIGN

    if (run_profile or "").strip().lower() != PROFILE_SOVEREIGN:
        return None

    from bernstein.core.security.deployment_profile import SovereignConfigError, load_config_snapshot

    try:
        return load_config_snapshot(workdir, require=True)
    except SovereignConfigError as exc:
        from bernstein.cli.errors import BernsteinError

        BernsteinError(
            what="Sovereign profile cannot resolve its source configuration",
            why=(
                f"{exc}. The residency posture is a projection of bernstein.yaml; an unreadable "
                "config would resolve to a permissive default posture and be attested as though "
                "the operator had declared it."
            ),
            fix="Restore a readable bernstein.yaml in the project root, then re-run with --profile sovereign",
        ).print()
        raise SystemExit(2) from exc


def _install_profile_network_policy(
    *,
    run_profile: str | None,
    allow_network: tuple[str, ...],
    workdir: Path,
    config_snapshot: dict[str, Any] | None = None,
) -> None:
    """Install the egress policy, sourcing sovereign egress from config (#2518).

    Under ``--profile sovereign`` the egress allow-list comes from
    ``bernstein.yaml`` (``sovereign.allowed_egress``), not ``--allow-network``,
    so the runtime network policy and the signed posture attestation are
    computed from the same config and cannot diverge (a deny-all attestation
    can never coexist with a runtime that quietly allows a destination).
    Everything else keeps the existing ``--allow-network`` behaviour.

    Args:
        config_snapshot: Pre-loaded snapshot shared with the attestation step.
            ``None`` loads it here, failing closed if it cannot be read.

    Raises:
        click.UsageError: When ``--allow-network`` is combined with
            ``--profile sovereign``.
        SystemExit: When the sovereign config is missing or unreadable.
    """
    if (run_profile or "").strip().lower() == "sovereign":
        from bernstein.core.security.deployment_profile import sovereign_egress_allowlist

        if allow_network:
            raise click.UsageError(
                "--allow-network is not accepted under --profile sovereign. Declare egress "
                "destinations in bernstein.yaml under sovereign.allowed_egress so the runtime "
                "network policy and the signed posture attestation stay in sync."
            )
        snapshot = (
            config_snapshot
            if config_snapshot is not None
            else _sovereign_config_snapshot(run_profile=run_profile, workdir=workdir)
        )
        egress = sovereign_egress_allowlist(snapshot)
        _install_network_policy(run_profile=run_profile, allow_network=egress)
    else:
        _install_network_policy(run_profile=run_profile, allow_network=allow_network)


def _refuse_sovereign_activation(*, workdir: Path, violations: tuple[str, ...], policy: Any) -> None:
    """Anchor a signed refusal record and abort the run.

    The refusal is evidence, not a console message: the same signed drift
    record the spawn gate emits is anchored in the HMAC audit chain, so an
    auditor sees why the profile refused to activate and can re-verify it under
    ``bernstein audit verify``. Nothing is attested - a posture that violates
    the profile must never be sealed as this install's sovereign posture.

    Raises:
        SystemExit: Always.
    """
    import time as _time

    from bernstein.cli.errors import BernsteinError
    from bernstein.core.security.audit_chain import AuditChainStore
    from bernstein.core.security.deployment_profile import DriftEvaluation, record_and_sign_drift

    evaluation = DriftEvaluation(
        drifted=False,
        reason="sovereign posture violates the profile; activation refused before attestation",
        attested_hash="",
        observed_hash=policy.posture_hash(),
        diverging_keys=(),
        observed_policy=policy,
        violations=violations,
    )
    _, record_sha256 = record_and_sign_drift(
        workdir=workdir,
        evaluation=evaluation,
        timestamp=int(_time.time()),
        chain=AuditChainStore(workdir / ".sdd" / "audit"),
    )
    BernsteinError(
        what="Sovereign profile activation refused: the live posture violates the profile",
        why="; ".join(violations),
        fix=(
            "Fix the settings above, then re-run with --profile sovereign. "
            "Inspect the full report with 'bernstein doctor sovereign'. "
            f"Signed refusal record: {record_sha256}"
        ),
    ).print()
    raise SystemExit(2)


def _activate_sovereign_profile(
    *,
    run_profile: str | None,
    workdir: Path,
    config_snapshot: dict[str, Any] | None = None,
) -> None:
    """Attest the sovereign residency posture at run start (issue #2518).

    No-op unless ``--profile sovereign`` was selected. When active, resolves
    the effective policy from the workspace config snapshot, **enforces the
    profile before sealing anything**, then signs the policy with the install's
    Ed25519 sovereign identity and anchors the attestation in the HMAC audit
    chain.

    Enforcement before attestation is the point: the checks run here are the
    same ones the spawn gate applies (config projection, endpoint certification,
    and the attested-equals-enforced egress invariant against the network policy
    installed moments earlier). Warning and attesting anyway would put a signed
    claim of a sovereign posture on the chain for a deployment that does not
    have one - and a signature is exactly what stops an auditor looking further.

    Raises:
        SystemExit: When the config is unreadable or the posture violates the
            profile. Nothing is attested in either case.
    """
    from bernstein.core.security.network_policy import PROFILE_SOVEREIGN

    if (run_profile or "").strip().lower() != PROFILE_SOVEREIGN:
        return

    import time as _time

    from bernstein.core.security.audit_chain import AuditChainStore
    from bernstein.core.security.deployment_profile import (
        SOVEREIGN_PROFILE,
        build_posture_attestation,
        resolve_effective_policy,
        sovereign_posture_violations,
    )
    from bernstein.core.security.network_policy import policy_from_env

    snapshot = (
        config_snapshot
        if config_snapshot is not None
        else _sovereign_config_snapshot(run_profile=run_profile, workdir=workdir)
    )
    policy = resolve_effective_policy(SOVEREIGN_PROFILE, snapshot)
    violations = sovereign_posture_violations(policy, workdir=workdir, runtime_policy=policy_from_env())
    if violations:
        _refuse_sovereign_activation(workdir=workdir, violations=violations, policy=policy)

    chain = AuditChainStore(workdir / ".sdd" / "audit")
    attestation = build_posture_attestation(
        workdir=workdir,
        policy=policy,
        timestamp=int(_time.time()),
        chain=chain,
    )
    console.print(f"[dim]Sovereign posture attested:[/dim] {attestation.posture_hash}")
    console.print(
        f"[dim]Egress posture:[/dim] {policy.network_egress}"
        + (f" {list(policy.egress_allowlist)}" if policy.egress_allowlist else "")
    )


def _show_dry_run_plan(
    workdir: Path,
    plan_file: Path | None,
    goal: str | None,
    seed_file: str | None,
    model_override: str | None,
    cli: str | None,
) -> None:
    """Show scheduling plan without executing.

    Load a saved plan when supplied. Otherwise synthesize one from an explicit
    goal or an explicit or discovered seed file. With none of these inputs,
    preview the open tasks on the running task server.

    Args:
        workdir: Project root directory.
        plan_file: Optional plan file path.
        goal: Optional goal string.
        seed_file: Optional seed file path.
        model_override: Model used for the cost estimate when supplied.
        cli: Compatibility parameter. Validated by the CLI before this call.
    """
    _ = cli  # Part of interface: --cli is validated by its click.Choice
    from rich.table import Table

    console.print("\n[bold]Dry-run mode: no agents will be spawned.[/bold]\n")

    if plan_file is not None:
        tasks = _load_dry_run_tasks(plan_file)
    elif goal is not None or seed_file is not None or find_seed_file() is not None:
        # Synthesize the plan from the seed/goal exactly as --plan-only does, so
        # a seed preview needs no running task server and a seed the real run
        # would reject is rejected here too (issues #2800, #2807), instead of
        # querying a server that --dry-run never started.
        effective_goal, team = _resolve_goal_and_team(workdir, goal, seed_file)
        _plan_obj, tasks = _build_synthetic_plan(effective_goal, team)
    else:
        # No seed/goal/plan: fall back to previewing a running server's backlog.
        tasks = _load_dry_run_tasks(None)

    if not tasks:
        console.print("[yellow]No tasks to schedule.[/yellow]")
        return

    table = Table(title="Dry-Run Scheduling Plan", show_header=True, header_style="bold cyan")
    table.add_column("#", justify="right")
    table.add_column("Role", style="cyan")
    table.add_column("Title")
    table.add_column("Model", style="green")
    table.add_column("Effort")
    table.add_column("Priority", justify="center")

    for i, task in enumerate(tasks, 1):
        table.add_row(
            str(i),
            task.role,
            task.title[:60] + "..." if len(task.title) > 60 else task.title,
            task.model or "auto",
            task.effort or "auto",
            str(task.priority),
        )

    console.print(table)

    deps_found = False
    for task in tasks:
        if task.depends_on:
            if not deps_found:
                console.print("\n[bold]Dependency graph:[/bold]")
                deps_found = True
            dep_str = ", ".join(task.depends_on)
            console.print(f"  {task.title} -> [{dep_str}]")

    est_model = model_override or "sonnet"
    console.print(f"\n  Total tasks: {len(tasks)}")
    if not model_cost_is_known(est_model):
        # No pricing-table entry: meters at $0 but is not free (issue #5337).
        console.print(f"  Estimated cost: unpriced ({est_model} not in pricing table)")
    else:
        low_usd, high_usd = estimate_run_cost(len(tasks), est_model)
        console.print(f"  Estimated cost: ${(low_usd + high_usd) / 2:.2f} (${low_usd:.2f}-${high_usd:.2f})")

    console.print("\n[green]Dry run complete. No agents were spawned.[/green]")


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def _detect_project_type(root: Path) -> str:
    """Auto-detect project type by checking for common config files.

    Args:
        root: Project root directory.

    Returns:
        Detected project type string (e.g. "python", "node", "go", "generic").
    """
    if (root / "pyproject.toml").exists() or (root / "setup.py").exists():
        return "python"
    if (root / "package.json").exists():
        return "node"
    if (root / "go.mod").exists():
        return "go"
    if (root / "Cargo.toml").exists():
        return "rust"
    return "generic"


def _default_constraints_for(project_type: str) -> list[str]:
    """Return sensible default constraints for a detected project type.

    Args:
        project_type: One of the types returned by ``_detect_project_type``.

    Returns:
        List of constraint strings.
    """
    mapping: dict[str, list[str]] = {
        "python": ["Python 3.12+", "pytest for tests", "ruff for linting"],
        "node": ["Node.js", "TypeScript preferred", "vitest or jest for tests"],
        "go": ["Go modules", "go test for tests"],
        "rust": ["Cargo for builds", "cargo test for tests"],
    }
    return mapping.get(project_type, [])


def _generate_default_yaml(project_type: str) -> str:
    """Generate a default bernstein.yaml with project-aware defaults.

    Args:
        project_type: Detected project type.

    Returns:
        YAML content string.
    """
    lines = [
        "# Bernstein orchestration config",
        "# Uncomment and edit the goal, then run: bernstein",
        "",
        '# goal: "Describe what you want the agents to build or improve"',
        "",
        "cli: auto  # Bernstein picks the best agent per task",
        "team: auto",
        'budget: "$10"',
        "",
        "quality_gates:",
        "  fix_proof: true",
    ]
    constraints = _default_constraints_for(project_type)
    if constraints:
        lines.extend(("", "constraints:"))
        for c in constraints:
            lines.append(f'  - "{c}"')
    lines.append("")
    return "\n".join(lines)


# Workspace paths ``bernstein init`` writes, relative to the directory it
# initialises. ``_init_impl`` writes them and :func:`plan_init_writes` reports
# them, both through these names. ``tests/unit/test_adopt_cmd.py`` holds the
# two to one list in both directions, so a dry run (``bernstein adopt
# --dry-run``, #5435) cannot silently under-report what init writes.
INIT_WORKSPACE_CONFIG = ".sdd/config.yaml"
INIT_RUNTIME_GITIGNORE = ".sdd/runtime/.gitignore"
INIT_PROJECT_CONFIG = "bernstein.yaml"
INIT_TEMPLATES_DIR = "templates"
INIT_ROOT_GITIGNORE = ".gitignore"
INIT_GITIGNORE_ENTRY = ".sdd/runtime/"

#: The path does not exist and init would create it.
PLAN_CREATE = "create"
#: The path exists and init leaves it untouched.
PLAN_EXISTS = "exists"
#: The root ``.gitignore`` exists without the runtime entry; init appends it.
PLAN_APPEND = "append"


@dataclass(frozen=True)
class PlannedWrite:
    """One path ``bernstein init`` would touch, and what it would do there.

    Attributes:
        path: POSIX path relative to the initialised directory.
        action: :data:`PLAN_CREATE`, :data:`PLAN_EXISTS` or :data:`PLAN_APPEND`.
    """

    path: str
    action: str


def plan_init_writes(root: Path) -> tuple[PlannedWrite, ...]:
    """Report what ``bernstein init`` would write under *root*, writing nothing.

    Mirrors :func:`_init_impl` decision for decision and in the same order:
    every ``SDD_DIRS`` entry, the workspace config, the runtime ``.gitignore``,
    ``bernstein.yaml``, the bundled templates (only when the install ships
    them) and the root ``.gitignore`` entry. Init never overwrites an existing
    file, so an existing path is reported as :data:`PLAN_EXISTS`.

    The README badge is not part of the plan: it is opt-in (``--add-badge``)
    and edits a file the operator owns.

    Args:
        root: The directory init would run against.

    Returns:
        The planned writes, in the order init performs them.
    """
    from bernstein import _BUNDLED_TEMPLATES_DIR  # type: ignore[reportPrivateUsage]

    planned = [PlannedWrite(rel, PLAN_EXISTS if (root / rel).is_dir() else PLAN_CREATE) for rel in SDD_DIRS]
    selected = find_seed_file(root) or (root / INIT_PROJECT_CONFIG)
    for rel in (INIT_WORKSPACE_CONFIG, INIT_RUNTIME_GITIGNORE, selected.relative_to(root).as_posix()):
        planned.append(PlannedWrite(rel, PLAN_EXISTS if (root / rel).exists() else PLAN_CREATE))
    if (root / INIT_TEMPLATES_DIR).exists():
        planned.append(PlannedWrite(INIT_TEMPLATES_DIR, PLAN_EXISTS))
    elif _BUNDLED_TEMPLATES_DIR.is_dir():
        planned.append(PlannedWrite(INIT_TEMPLATES_DIR, PLAN_CREATE))
    gitignore = root / INIT_ROOT_GITIGNORE
    if not gitignore.exists():
        planned.append(PlannedWrite(INIT_ROOT_GITIGNORE, PLAN_CREATE))
    elif INIT_GITIGNORE_ENTRY in gitignore.read_text(encoding="utf-8", errors="replace"):
        planned.append(PlannedWrite(INIT_ROOT_GITIGNORE, PLAN_EXISTS))
    else:
        planned.append(PlannedWrite(INIT_ROOT_GITIGNORE, PLAN_APPEND))
    return tuple(planned)


def is_codespace_runtime() -> bool:
    """Return True when running inside a GitHub Codespace.

    GitHub injects ``CODESPACES=true`` into every Codespace shell. The
    devcontainer also sets ``BERNSTEIN_REMOTE_QUICKSTART=1`` so a manual
    opt-in is possible from any other remote-container surface that
    follows the same convention.
    """
    if os.environ.get("CODESPACES", "").lower() == "true":
        return True
    return os.environ.get("BERNSTEIN_REMOTE_QUICKSTART", "") == "1"


@click.command("init")
@click.option(
    "--dir",
    "target_dir",
    default=".",
    show_default=True,
    help="Directory to initialise (default: current directory).",
)
@click.option(
    "--add-badge",
    "add_badge",
    is_flag=True,
    default=False,
    help=(
        "Insert a shields.io 'powered by bernstein' badge into README.md. "
        "Use --badge-variant to pick the wording (default: signed)."
    ),
)
@click.option(
    "--badge-variant",
    "badge_variant",
    default="signed",
    show_default=True,
    type=click.Choice(["signed", "audited-by", "orchestrated-by", "crew-managed-by"]),
    help="Badge variant when --add-badge is passed.",
)
@click.option(
    "--remote",
    "remote",
    is_flag=True,
    default=False,
    help=(
        "Initialise for a remote container quickstart (e.g. GitHub Codespaces). "
        "Skips local-binary checks that would fail in a fresh container."
    ),
)
@click.option(
    "--wizard",
    "-w",
    "wizard",
    is_flag=True,
    default=False,
    help="Run interactive setup wizard to configure the workspace.",
)
@click.option(
    "--non-interactive",
    "non_interactive",
    is_flag=True,
    default=False,
    help="With --wizard: take the wizard's defaults without prompting. Plain init never prompts.",
)
def init(
    target_dir: str,
    *,
    add_badge: bool = False,
    badge_variant: str = "signed",
    remote: bool = False,
    wizard: bool = False,
    non_interactive: bool = False,
) -> None:
    """Init workspace -- create .sdd/ structure and bernstein.yaml."""
    if wizard:
        # The wizard is a separate implementation, not a mode of _init_impl:
        # it writes its own bernstein.yaml and never reaches the badge or
        # remote-container code below. Accepting those flags here would drop
        # them silently, which reads to the operator as the flag not working.
        unhonoured = [name for name, used in (("--add-badge", add_badge), ("--remote", remote)) if used]
        if unhonoured:
            raise click.UsageError(
                f"{' and '.join(unhonoured)} cannot be combined with --wizard: the wizard does not run "
                "that path. Run `bernstein init --wizard` first, then `bernstein init` with those flags."
            )

        from bernstein.cli.commands.init_wizard_cmd import init_wizard_cmd

        ctx = click.get_current_context()
        ctx.invoke(init_wizard_cmd, target_dir=target_dir, non_interactive=non_interactive)
        return

    try:
        _init_impl(
            target_dir,
            add_badge=add_badge,
            badge_variant=badge_variant,
            remote=remote,
        )
    except (click.UsageError, SystemExit):
        raise
    except BaseException as exc:
        handle_first_run_exception(exc, verbose=_is_verbose())


def _is_verbose() -> bool:
    """Return True when the active Click context flagged ``--verbose``."""
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return False
    raw_obj: object = ctx.obj
    if not isinstance(raw_obj, dict):
        return False
    obj: dict[str, object] = raw_obj  # type: ignore[assignment]
    return bool(obj.get("VERBOSE", False))


def ensure_workspace_templates_and_gitignore(root: Path) -> None:
    """Copy bundled templates and add ``.sdd/runtime/`` to root ``.gitignore`` if needed."""
    templates_dst = root / INIT_TEMPLATES_DIR
    if not templates_dst.exists():
        import shutil

        from bernstein import _BUNDLED_TEMPLATES_DIR  # type: ignore[reportPrivateUsage]

        if _BUNDLED_TEMPLATES_DIR.is_dir():
            shutil.copytree(_BUNDLED_TEMPLATES_DIR, templates_dst)
            console.print("[green]Created[/green] templates/ (default roles & prompts)")

    root_gi_path = root / INIT_ROOT_GITIGNORE
    gitignore_entry = INIT_GITIGNORE_ENTRY
    if root_gi_path.exists():
        existing = root_gi_path.read_text()
        if gitignore_entry not in existing:
            root_gi_path.write_text(existing.rstrip("\n") + f"\n{gitignore_entry}\n")
            console.print(f"[green]Updated[/green] .gitignore (added {gitignore_entry})")
    else:
        root_gi_path.write_text(f"{gitignore_entry}\n")
        console.print(f"[green]Created[/green] .gitignore (added {gitignore_entry})")


def _init_impl(
    target_dir: str,
    *,
    add_badge: bool,
    badge_variant: str,
    remote: bool = False,
) -> None:
    """Concrete init implementation; wrapped by :func:`init` for hinting."""
    print_banner()
    root = Path(target_dir).resolve()
    console.print(f"Initialising Bernstein workspace in [bold]{root}[/bold]")

    # Remote-quickstart mode: assume a fresh container without the local
    # CLI binaries (brew/pipx/uv may not be present yet). The flag is
    # auto-enabled when running inside a Codespace so users hitting the
    # devcontainer postCreate get the right defaults without remembering
    # the flag.
    if remote or is_codespace_runtime():
        remote = True
        console.print("[cyan]Remote-quickstart mode[/cyan]: skipping local-binary checks (Codespaces / devcontainer).")

    # Auto-detect project type. Skipped in remote mode because the
    # detection probes local toolchains (e.g. brew adapter check) that
    # are not expected to be installed in a fresh container.
    if not remote:
        project_type = _detect_project_type(root)
        if project_type != "generic":
            console.print(f"[cyan]Detected[/cyan] {project_type} project")
    else:
        project_type = "generic"

    for d in SDD_DIRS:
        p = root / d
        p.mkdir(parents=True, exist_ok=True)

    # Write a minimal default config
    config_path = root / INIT_WORKSPACE_CONFIG
    if not config_path.exists():
        config_path.write_text(
            "# Bernstein workspace config\n"
            "server_port: 8052\n"
            "max_workers: 6\n"
            "default_model: sonnet\n"
            "default_effort: high\n"
        )
        console.print(f"[green]Created[/green] {config_path.relative_to(root)}")

    # Write a .gitignore for the runtime dir
    gi_path = root / INIT_RUNTIME_GITIGNORE
    if not gi_path.exists():
        gi_path.write_text("*.pid\n*.log\n")

    # Create bernstein.yaml in project root if not present
    yaml_path = find_seed_file(root) or (root / INIT_PROJECT_CONFIG)
    if not yaml_path.exists():
        yaml_path.write_text(_generate_default_yaml(project_type))
        console.print(f"[green]Created[/green] {yaml_path.relative_to(root)}")

    ensure_workspace_templates_and_gitignore(root)

    # Optional: inject a "powered by bernstein" badge into README.md
    if add_badge:
        from bernstein.cli.badge import get_variant, inject_badge

        readme_path = root / "README.md"
        try:
            variant = get_variant(badge_variant)
        except KeyError:
            console.print(f"[yellow]Skipped[/yellow] badge: unknown variant {badge_variant!r}")
        else:
            if not readme_path.exists():
                console.print("[yellow]Skipped[/yellow] badge: README.md not found")
            else:
                changed = inject_badge(readme_path, variant)
                if changed:
                    console.print(f"[green]Updated[/green] README.md (added '{variant.name}' badge)")
                else:
                    console.print("[dim]README.md already has a bernstein badge - skipped.[/dim]")

    # Print clear next steps
    console.print("")
    console.print("[green]Done.[/green] Next steps:")
    from bernstein.cli.first_run_readiness import project_handoff

    project_handoff(root, remote=remote).render(console)
    console.print("")
    # ``examples/`` is a repo directory and is not part of the wheel, so an
    # operator who installed from PyPI has no such path to look at. The
    # scenario behind ``demo --flask-todo`` carries its own inline copy of the
    # sample project and works from any install.
    console.print(
        "  See [link=https://docs.bernstein.run/en/latest/]docs[/link] "
        "or run [bold]bernstein demo --flask-todo[/bold] for a working example."
    )


def _signal_orchestrator_shutdown(*, reason: str = "cli detected run completion") -> None:
    """Best-effort belt-and-braces graceful-shutdown signal to the orchestrator.

    The orchestrator has its own quiescence self-stop (see
    ``core/orchestration/orchestrator.py`` tick-quiescence handling) that
    should already have terminated the run by the time the CLI observes
    completion. This call exists purely as a backstop: if the self-stop
    ever fails to fire, the CLI still nudges the server's ``POST /shutdown``
    route (see ``core/routes/status_lifecycle.py::shutdown_server``) so the
    run does not hang forever.

    This call is idempotent and never raises: a connection error or 404
    almost always means the orchestrator already stopped itself, which is
    treated as success (not a failure of this signal).
    """
    target = f"{SERVER_URL}/shutdown"
    try:
        resp = httpx.post(
            target,
            json={"reason": reason},
            timeout=3.0,
            headers=auth_headers(),
        )
        if resp.status_code == 404:
            logger.info(
                "cli_shutdown_signal: sent target=%s result=already_stopped "
                "(404 - server likely self-stopped and torn down its routes)",
                target,
            )
            return
        resp.raise_for_status()
        logger.info(
            "cli_shutdown_signal: sent target=%s result=acknowledged response=%s",
            target,
            resp.json() if resp.content else None,
        )
    except httpx.ConnectError:
        logger.info(
            "cli_shutdown_signal: sent target=%s result=already_stopped "
            "(connection refused - orchestrator process already exited via self-stop)",
            target,
        )
    except Exception as exc:
        logger.info(
            "cli_shutdown_signal: sent target=%s result=error error=%s "
            "(non-fatal - orchestrator quiescence self-stop is the primary path)",
            target,
            exc,
        )


def _spawner_liveness_from_health(health_payload: Any) -> Liveness | None:
    """Read the task server's opinion of the orchestrator, or ``None``.

    ``GET /health`` reports ``components.spawner.status``
    (``core/routes/status_dashboard.py::_health_components``). The server runs
    that check from inside its own process, which matters because the server
    and the orchestrator are started together by
    ``core/orchestration/bootstrap.py`` and therefore share a pid namespace,
    while the CLI may not: the shipped container image runs the orchestrator in
    a container, so a CLI outside it cannot see the orchestrator's pid at all.

    This is NOT an independent second opinion, and callers must not treat it as
    one. The server reads the SAME ``spawner.pid`` file and runs a plain
    ``os.kill(pid, 0)`` on it, with none of the guards
    :func:`classify_pidfile_liveness` applies: no mtime attribution, no
    command-line identity, no zombie rejection. It is a strictly weaker read of
    the same evidence. Treating its ``down`` as corroboration would let the
    cruder observer override every guard the stricter one applies, and only in
    the destructive direction. Hence :func:`_orchestrator_liveness` uses it as a
    veto and never as a source of a verdict.

    Returns ``None`` when the server expresses no opinion (older server, no
    ``sdd_dir`` configured, or no pidfile yet).
    """
    if not isinstance(health_payload, dict):
        return None
    components = health_payload.get("components")
    if not isinstance(components, dict):
        return None
    spawner = components.get("spawner")
    if not isinstance(spawner, dict):
        return None
    status = str(spawner.get("status") or "").strip().lower()
    if status == "ok":
        return LIVENESS_ALIVE
    if status == "down":
        return LIVENESS_GONE
    return None


def _orchestrator_liveness(
    health_payload: Any = None,
    *,
    pidfile_not_before: float | None = None,
) -> tuple[Liveness, int | None]:
    """Classify the orchestrator as ``alive``, ``gone``, or ``unknown``.

    Returns ``(liveness, pid)``. The pid is returned so a caller tracking a
    streak of observations can tell "still the same dead process" from "a
    different process, so something restarted it".

    Every answer other than ``unknown`` requires positive LOCAL evidence, and
    the task server can only veto it:

    * **The local pidfile probe** (:func:`classify_pidfile_liveness` over
       ``.sdd/runtime/spawner.pid``) is the sole source of a verdict. It is the
       same classifier the recovery supervisor in
       ``core/orchestration/bootstrap.py`` uses, so the two subsystems cannot
       hold different definitions of "gone", and it is the only observer that
       applies mtime attribution, command-line identity and zombie rejection.
    * **The task server** (``/health`` -> ``components.spawner``) can veto, and
       nothing else. It is not an independent witness: it reads the same pidfile
       with a bare ``os.kill``, with none of those guards (see
       :func:`_spawner_liveness_from_health`). Letting its ``down`` stand in for
       local evidence would make every guard above overridable by the cruder
       read of the same file, and only in the direction that reaps. What it CAN
       do is see the orchestrator's pid namespace when this CLI cannot, so its
       ``ok`` is allowed to overrule a local ``gone``.

    ==============  ==============  =========
    local probe     server says     result
    ==============  ==============  =========
    ``gone``        ``down``        ``gone``
    ``gone``        no opinion      ``gone``
    ``gone``        ``ok``          ``unknown``  (veto)
    ``alive``       ``ok``          ``alive``
    ``alive``       no opinion      ``alive``
    ``alive``       ``down``        ``unknown``  (veto)
    ``unknown``     anything        ``unknown``
    ==============  ==============  =========

    The bottom row is the one the earlier revision got wrong: a missing,
    unreadable, or previous-run pidfile used to become ``gone`` on the server's
    say-so, contradicting the classifier's own contract and leaving ``pid`` as
    ``None`` so a restart could not even be detected as a pid change.

    ``pidfile_not_before`` is forwarded to the local probe so a pidfile left
    behind by a previous run cannot be read as this run's death. Pass ``None``
    once the orchestrator has actually been observed alive during this wait --
    at that point the pidfile is known to describe a process of this run
    regardless of its mtime.
    """
    server_view = _spawner_liveness_from_health(health_payload)
    local_view, pid = classify_pidfile_liveness(
        Path(SDD_PID_SPAWNER),
        not_before=pidfile_not_before,
        expect_cmdline=ORCHESTRATOR_PROCESS_MARKERS,
    )
    if local_view == LIVENESS_UNKNOWN:
        return LIVENESS_UNKNOWN, pid
    if server_view is not None and server_view != local_view:
        return LIVENESS_UNKNOWN, pid
    return local_view, pid


#: Consecutive SUCCESSFUL OBSERVATIONS that must all find the orchestrator gone
#: before the run is declared over. A poll that could not reach the server is
#: not an observation and resets the count: see
#: ``_ORCHESTRATOR_GONE_CONFIRM_WINDOW_S``.
_ORCHESTRATOR_GONE_CONFIRMATIONS = 3
#: Monotonic seconds the confirming observations must span, derived from the
#: recovery supervisor's poll period rather than picked: ``run_watchdog`` in
#: ``core/orchestration/bootstrap.py`` restarts a dead orchestrator, so a dead
#: pid is a RECOVERABLE state for up to one of its poll periods plus the
#: restart itself. Three periods leaves the supervisor at least two full
#: chances to act; if it did, the restarted process is observed alive (or under
#: a new pid) and the streak resets, so the verdict cannot win that race.
#:
#: Measured on ``time.monotonic()``, the same clock the supervisor sleeps on.
#: On the wall clock an ordinary forward step -- an NTP correction, a container
#: clock sync, a laptop resume -- satisfies the window without any real time
#: passing, and a suspend-resume is the worst case: the supervisor's monotonic
#: clock does not advance while suspended, so it wakes with zero extra restart
#: attempts made while a wall-clock window would already read as satisfied.
_ORCHESTRATOR_GONE_CONFIRM_WINDOW_S = 3.0 * WATCHDOG_POLL_S
#: Monotonic slack allowed between two consecutive confirming observations
#: before the streak is restarted. Without it, elapsed time in which this loop
#: was not actually observing -- a hung request, a stopped process, a long GC
#: pause -- would count towards the window just as if it had been.
_ORCHESTRATOR_GONE_MAX_OBSERVATION_GAP_S = 2.0 * WATCHDOG_POLL_S

#: Monotonic seconds a quiescent board that still holds a FAILED task must be
#: re-observed across before the run is believed over.
#:
#: Sized from where the gap comes from, not from one stopwatch reading. The
#: tick loop's retry sweep (step 4b) iterates the snapshot fetched at step 1,
#: so a task the reap fails LATER in the same tick is first offered to
#: ``maybe_retry_task`` on the NEXT tick: the gap is one whole tick's WALL
#: duration, not ``ORCHESTRATOR.tick_interval_s`` (3.0s), and a tick that runs
#: git hygiene and worktree GC is far longer than its sleep - which is why
#: this is not derived from the tick period. Measured 2026-09-03: a task
#: failed at 01:30:04, its retry was created at 01:30:28, and the CLI called
#: the run terminal 2s into that 24s window and exited while the run went on
#: retrying until 01:57:15. 45s is that gap with roughly 2x headroom.
#:
#: Soft by construction: a pathologically long tick can outlast it, and the
#: cost of that is the old defect at much lower probability. The cost of a
#: longer window is every already-finished run's CLI waiting it out, since a
#: task that exhausted its retries stays ``failed`` for the rest of the run.
#:
#: Unlike the "orchestrator gone" verdict this window needs no
#: observation-gap guard: each confirming poll is a POSITIVE reading of the
#: whole board, not an inference from a process's absence.
_QUIESCENCE_RETRY_CONFIRM_WINDOW_S = 45.0


def _looks_like_status_histogram(payload: dict[str, Any]) -> bool:
    """Whether *payload* is recognisably a per-status task histogram.

    ``GET /tasks/counts`` returns integer counts keyed by task status plus
    ``total``. An error body is also a dict, and every status key is simply
    absent from it, so counting one yields a confident zero for a run that may
    have any amount of work outstanding. Requires ``total`` plus at least one
    known status bucket, all integral.
    """
    if not isinstance(payload.get("total"), int):
        return False
    known = ("open", "claimed", "in_progress", "orphaned", "done", "failed")
    return any(isinstance(payload.get(key), int) for key in known)


def _incomplete_declared_counts(status_payload: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
    """Return ``(n_incomplete_declared, full_histogram_or_None)`` for the run.

    ``GET /status`` reports only ``open``/``claimed``/``done``/``failed``/
    ``refused``. Two of the four statuses that mean "declared but never
    finished" -- ``in_progress`` and ``orphaned`` -- have no bucket in that
    payload at all, so counting them from it always yields zero no matter how
    many tasks are stuck in them. ``GET /tasks/counts`` is the full per-status
    histogram and is the only source that can answer this question.

    The second element is ``None`` when the full histogram was unavailable and
    the ``/status`` payload had to be used instead. Callers must treat that as
    "this count may be an undercount" and must not conclude anything terminal
    from a zero.

    A dict that is not a histogram -- an error body such as
    ``{"detail": "Not Found"}`` from a server that does not serve the route --
    is rejected rather than accepted as an all-zero histogram. Counting it as
    complete would report "nothing outstanding" for every run.
    """
    from bernstein.core.quality.retrospective import count_incomplete_declared

    full_counts = server_get("/tasks/counts")
    if isinstance(full_counts, dict) and _looks_like_status_histogram(full_counts):
        return count_incomplete_declared(full_counts), full_counts
    return count_incomplete_declared(status_payload), None


def _retry_may_still_be_queued(status_payload: dict[str, Any], full_counts: dict[str, Any] | None) -> bool:
    """Does the run hold a FAILED task whose retry may still be queued?

    ``failed`` is the only bucket that answers this. The tick loop's retry
    sweep (step 4b) offers ``maybe_retry_task`` the ``failed`` list and nothing
    else, so a cancelled, refused or abandoned task - and either blocked-by-*
    state - can never grow new work on a later tick and must not hold a
    finished run open. ``orphaned`` never reaches this test at all: it is in
    ``_INCOMPLETE_DECLARED_STATUSES``, so the histogram veto in
    :func:`_is_quiescent` has already answered "not quiescent".

    Unlike ``in_progress``/``orphaned``, ``failed`` HAS a bucket in the
    ``/status`` payload, so the fallback is a real count rather than the
    structural zero that makes an undercount dangerous elsewhere in this
    module. The check therefore keeps working when ``/tasks/counts`` is
    unavailable, which is the poll the original defect fired on.
    """
    counts = full_counts if isinstance(full_counts, dict) else status_payload
    return int(counts.get("failed", 0) or 0) > 0


def _is_quiescent(
    *,
    total: int,
    open_count: int,
    claimed_count: int,
    agent_count: int,
    n_incomplete: int,
    counts_are_complete: bool,
) -> bool:
    """Whether every declared task has reached a terminal outcome, right now.

    One definition, shared by the waiting path and the single-poll path, so the
    two cannot drift into disagreeing about whether a run has finished. The
    waiting path adds one confirmation on top: a quiescent board that still
    holds a failed task is re-observed across
    ``_QUIESCENCE_RETRY_CONFIRM_WINDOW_S`` before it is believed, because the
    retry of a just-failed task is created on a later orchestrator tick.

    The ``open``/``claimed`` test alone calls a run finished while a task sits
    in ``in_progress`` or ``orphaned``, because ``/status`` has no bucket for
    either, so the full histogram gets a veto whenever it is available. That
    only ever tightens the test.

    Unlike the "orchestrator gone" verdict this is a POSITIVE observation --
    every task is accounted for in a terminal bucket -- rather than an inference
    from a process's absence, so it needs no confirmation window and is safe to
    conclude from a single poll.
    """
    quiescent = total > 0 and open_count == claimed_count == 0 and agent_count == 0
    if quiescent and counts_are_complete and n_incomplete > 0:
        return False
    return quiescent


def _poll_quiescent_status() -> dict[str, Any] | None:
    """One poll: the ``/status`` payload iff the run is observably quiescent.

    For the CLI paths that do NOT wait for completion (the dashboard, the Rich
    fallback, and the non-interactive detach). Those paths still have to map an
    already-finished run onto an exit code, or ``bernstein run && deploy``
    deploys on a run whose tasks all failed just because the operator did not
    pass ``--quiet`` (issue #3010).

    Returns ``None`` for every other state, including "still running" and
    "server unreachable". Only quiescence is reported here: the "orchestrator
    gone" verdict is an inference from absence that requires a confirmation
    window spanning several observations, which a single poll cannot supply, so
    it stays on the waiting path alone.
    """
    status_payload = server_get("/status")
    health_payload = server_get("/health")
    if not (isinstance(status_payload, dict) and isinstance(health_payload, dict)):
        return None
    n_incomplete, full_counts = _incomplete_declared_counts(status_payload)
    if full_counts is not None:
        status_payload["task_counts"] = full_counts
    if not _is_quiescent(
        total=int(status_payload.get("total", 0) or 0),
        open_count=int(status_payload.get("open", 0) or 0),
        claimed_count=int(status_payload.get("claimed", 0) or 0),
        agent_count=int(health_payload.get("agent_count", 0) or 0),
        n_incomplete=n_incomplete,
        counts_are_complete=full_counts is not None,
    ):
        return None
    return status_payload


#: Statuses that mean a task was actually picked up by an agent at some
#: point. Deliberately excludes ``open``: an unclaimed task with no live
#: agent is the ordinary gap before the next agent spawns for it, not
#: evidence that anything died.
_CLAIMED_BUT_STUCK_STATUSES: Final[frozenset[str]] = frozenset({"claimed", "in_progress", "orphaned"})


def _poll_no_plan_after_spawn() -> dict[str, Any] | None:
    """One poll: the ``/status`` payload iff a spawned agent died before any plan formed.

    Covers a shape neither :func:`_poll_quiescent_status` nor
    :func:`_wait_for_run_completion`'s "orchestrator gone" verdict catches: the
    orchestrator subprocess is still alive and ticking, but the agent it spawned
    died almost immediately, the goal was never decomposed, and the single root
    task it left behind never advances past a declared-but-unfinished status.
    That shape reads as ``open == claimed == 0`` at the top level whenever the
    task is stuck ``in_progress``/``orphaned`` rather than ``claimed``, so it is
    NOT quiescent, and the orchestrator process itself never exits, so it is not
    "gone" either -- both existing checks correctly report "still running" and
    the CLI would otherwise detach silently (issue #3528).

    Unlike the "orchestrator gone" verdict, ``agent_count`` here is a live
    figure the task server reports directly rather than an inference from a
    pidfile, so a single reading of "no agent registered" needs no confirmation
    window. The false-positive this must avoid is the ordinary startup window,
    where the same ``agent_count == 0`` reading means "hasn't spawned yet" --
    callers must only invoke this once :func:`_await_first_spawn_outcome` has
    already confirmed an agent was alive at some point in this run.

    Returns ``None`` for every other state, including "still running
    normally", "at least one task has ever reached a terminal state" (a real
    plan produced real output, whatever is stuck now is a different failure),
    and "server unreachable".
    """
    status_payload = server_get("/status")
    health_payload = server_get("/health")
    if not (isinstance(status_payload, dict) and isinstance(health_payload, dict)):
        return None
    if int(health_payload.get("agent_count", 0) or 0) != 0:
        return None
    n_incomplete, full_counts = _incomplete_declared_counts(status_payload)
    if full_counts is not None:
        status_payload["task_counts"] = full_counts
    total = int(status_payload.get("total", 0) or 0)
    # Exactly one declared task (the manager's own decompose task) and it is
    # still the only thing in the graph: decomposition never happened, so no
    # plan was ever produced. A run that got as far as declaring child tasks
    # has a plan, even if something else about it later goes wrong -- that is
    # a different failure with its own diagnosis, not this one.
    if total != 1 or n_incomplete != 1:
        return None
    # "open" alone is not evidence of a death: an unclaimed task with no
    # live agent is the ordinary gap before the next agent picks it up, and
    # that gap is exactly as wide whether an agent died or one simply
    # hasn't spawned for it yet. What is only explained by a death is a task
    # that WAS claimed -- ``claimed``, ``in_progress``, or ``orphaned`` --
    # with nobody left holding it.
    counts = full_counts if full_counts is not None else status_payload
    was_claimed = sum(int(counts.get(status, 0) or 0) for status in _CLAIMED_BUT_STUCK_STATUSES)
    if was_claimed != 1:
        return None
    return status_payload


#: Ceiling for the terminal-state wait when the caller names no other.
_RUN_WAIT_DEFAULT_S = 3600.0
#: Bounded post-quiescence grace window for ``run_completed`` / ``.finalized``
#: before ``--wait`` gives up on a hung or unfinalized orchestrator.
_JOURNAL_FINALIZATION_GRACE_S = 30.0


def _read_positive_pid(pidfile: Path) -> int | None:
    """Read a positive integer PID from *pidfile*, or ``None`` if absent/invalid."""
    try:
        value = int(pidfile.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return value if value > 0 else None


def _classify_run_owner(
    sdd_dir: Path,
    *,
    not_before: float | None = None,
) -> tuple[str, Any]:
    """Classify ``spawner-run-owner.json`` as ``absent``, ``stale``, ``corrupt``, or ``active``."""
    from bernstein.core.orchestration.run_closure_owner import owner_path, read_spawner_run_owner
    from bernstein.core.platform_compat import process_alive

    path = owner_path(sdd_dir)
    try:
        owner_mtime = path.stat().st_mtime
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "corrupt", None

    owner = read_spawner_run_owner(sdd_dir)
    if owner is None:
        if not_before is not None and owner_mtime < not_before:
            return "stale", None
        return "corrupt", None

    spawner_pid = _read_positive_pid(sdd_dir / "runtime" / "spawner.pid")
    if spawner_pid is not None and spawner_pid != owner.pid:
        return "stale", None

    if not_before is not None and owner_mtime < not_before and not process_alive(owner.pid):
        return "stale", None

    return "active", owner


def _is_finalizing_sentinel_satisfied(runtime_dir: Path, run_id: str) -> bool:
    """Return True unless an active ``.finalizing`` sentinel lacks a matching ``.finalized``."""
    import json

    finalizing = runtime_dir / ".finalizing"
    try:
        finalizing_stat = finalizing.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False

    finalized = runtime_dir / ".finalized"
    try:
        finalized_stat = finalized.stat()
        raw_text = finalized.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError:
        return False

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict) and "run_id" in parsed:
        return parsed.get("run_id") == run_id

    return finalized_stat.st_mtime_ns >= finalizing_stat.st_mtime_ns


def _is_run_journal_finalized(
    workdir: Path | None = None,
    *,
    not_before: float | None = None,
) -> bool:
    """Whether the active foreground run has journaled ``run_completed`` and finished ``.finalizing``.

    When ``.sdd/runtime/spawner-run-owner.json`` binds this workdir to a
    foreground run, wait-mode callers must confirm that the orchestrator
    actually flushed ``run_completed`` (and finished any in-progress
    ``.finalizing`` section) before declaring completion (issue #6089).

    When no foreground owner record exists on disk (for example, mocked or
    remote servers without a local ``.sdd`` tree), no local journal can lag
    behind HTTP ``/status``, so the check does not block completion.
    """
    from bernstein.core.replay.journal import contained_run_journal, load_events

    root = Path.cwd() if workdir is None else Path(workdir)
    sdd_dir = root / ".sdd"
    owner_state, owner = _classify_run_owner(sdd_dir, not_before=not_before)
    if owner_state == "absent":
        return True
    if owner_state != "active" or owner is None:
        return False
    journal_path = contained_run_journal(sdd_dir / "runs", owner.run_id)
    if journal_path is None:
        return False
    try:
        events = load_events(journal_path).events
    except OSError as exc:
        logger.warning("Could not read run journal %s while waiting for finalization: %s", journal_path, exc)
        return False
    if not any(
        event.get("event") == "run_completed" and event.get("run_id") in (None, "", owner.run_id) for event in events
    ):
        return False
    return _is_finalizing_sentinel_satisfied(sdd_dir / "runtime", owner.run_id)


def _is_active_owner_positively_dead(
    sdd_dir: Path,
    *,
    not_before: float | None = None,
    health_payload: Any = None,
) -> bool:
    """Return True when this run's attributed owner PID is positively dead and unvetoed."""
    from bernstein.core.platform_compat import process_alive

    owner_state, owner = _classify_run_owner(sdd_dir, not_before=not_before)
    if owner_state != "active" or owner is None:
        return False
    if _spawner_liveness_from_health(health_payload) == LIVENESS_ALIVE:
        return False
    return not process_alive(owner.pid)


def _wait_for_run_completion(
    *,
    poll_interval_s: float = 2.0,
    timeout_s: float = _RUN_WAIT_DEFAULT_S,
) -> dict[str, Any] | None:
    """Poll the server until the run reaches a terminal state.

    Args:
        poll_interval_s: Delay between status polls.
        timeout_s: Maximum total time to wait.

    Returns:
        The ``/status`` payload IF AND ONLY IF the run actually reached a
        terminal state, else ``None``.

        There are two terminal states, and both return a payload:

        * **Quiescent** -- no declared task is still open/claimed/in-progress/
          orphaned and no agent is live: every declared task reached a terminal
          outcome.
        * **Orchestrator gone with unfinished tasks** -- the spawner process
          has been observed gone across a confirmation window while declared
          tasks are still non-terminal, so the run is over and its goal was not
          met (issue #3010).

        A ``None`` return means "no verdict": the deadline expired (or the
        server stayed unreachable) while the run was still genuinely in
        flight. It must NOT be read as a failed run -- callers deriving an
        exit code have to treat it as unknown and stay at 0, because the
        orchestrator may still be working and may complete every task.

        Returning the last observed (non-quiescent) payload for that case
        instead would hand callers a mid-flight snapshot that by definition
        still has work outstanding -- exactly why quiescence was never
        detected -- so a run that merely outlived the wait deadline would be
        misreported as unhealthy. Multi-hour goals are designed for (see the
        scope timeouts in ``core/defaults.py``, up to 7200s against this 3600s
        default deadline), which makes that misread the common case rather
        than an edge one.

    What the "orchestrator gone" verdict actually requires, and why:

    This verdict is the input to a non-zero exit code on a run an operator may
    still be watching, so it is built to be wrong in one direction only. Every
    condition below must hold on the SAME poll, and all of them must hold on
    ``_ORCHESTRATOR_GONE_CONFIRMATIONS`` consecutive SUCCESSFUL OBSERVATIONS
    spanning at least ``_ORCHESTRATOR_GONE_CONFIRM_WINDOW_S`` of monotonic time:

    * :func:`_orchestrator_liveness` returns ``gone`` -- which needs positive
      local evidence of death from a pidfile attributable to this run, and needs
      the task server (which shares the orchestrator's pid namespace, unlike
      this CLI) not to contradict it.
    * the pid has not changed since the streak began. A different pid means
      something restarted the orchestrator, which resets the streak.
    * no agent is reported live.
    * at least one declared task is still non-terminal, counted from the FULL
      per-status histogram. A partial histogram cannot support this verdict at
      all, because its zero is indistinguishable from an undercount.

    "Consecutive successful observations" is the load-bearing phrase, and
    elapsed time is not a substitute for it. The window exists to give the
    recovery supervisor room to restart the orchestrator, so it may only be
    satisfied by time in which a restart was actually possible AND would have
    been seen. A poll that could not reach ``/status`` or ``/health`` is not an
    observation: it resets the streak. That case is not hypothetical -- when the
    task server is down, ``bootstrap._restart_spawner`` returns ``-1`` and
    refuses to restart the orchestrator at all, so a server outage is precisely
    the period during which recovery is impossible, and counting it as
    confirmation would fire the verdict just as the recovery sequence reaches
    the orchestrator. Two consecutive confirming observations more than
    ``_ORCHESTRATOR_GONE_MAX_OBSERVATION_GAP_S`` apart also restart the streak,
    so time this loop spent not observing cannot be credited either.

    Anything short of all that -- a single dead-pid reading, a server that
    contradicts the local probe, a pidfile predating this run, an unreachable
    server, an expired deadline -- yields no verdict and lets the run continue.
    The cost of that is a healthy run's CLI waiting longer than it had to. The
    cost of the opposite bias is telling an operator that a run which is still
    working has failed.
    """
    # Monotonic, matching the comment below and
    # _ORCHESTRATOR_GONE_CONFIRM_WINDOW_S: a wall clock stepped forward
    # satisfies this window without any real time passing.
    deadline = time.monotonic() + timeout_s
    orchestrator_seen_alive = False
    # Streak state. All timing here is monotonic: see
    # _ORCHESTRATOR_GONE_CONFIRM_WINDOW_S for why the wall clock cannot be used.
    gone_since: float | None = None
    gone_last_seen: float | None = None
    gone_polls = 0
    gone_pid: int | None = None
    quiescent_since: float | None = None
    finalization_wait_since: float | None = None
    finalization_wait_logged = False
    owner_seen_alive = False
    shutdown_signaled = False
    pending_quiescent_payload: dict[str, Any] | None = None

    def _send_shutdown_once(reason: str) -> None:
        nonlocal shutdown_signaled
        if not shutdown_signaled:
            _signal_orchestrator_shutdown(reason=reason)
            shutdown_signaled = True

    def _resolve_quiescent_finalization(mono_now: float, health_obj: Any = None) -> dict[str, Any] | None:
        nonlocal finalization_wait_logged, owner_seen_alive
        assert pending_quiescent_payload is not None
        sdd_dir = Path.cwd() / ".sdd"
        owner_not_before = None if owner_seen_alive else _CLI_RUN_EPOCH
        owner_state, owner = _classify_run_owner(sdd_dir, not_before=owner_not_before)
        if (
            owner_state == "active"
            and owner is not None
            and not _is_active_owner_positively_dead(sdd_dir, not_before=owner_not_before, health_payload=health_obj)
        ):
            owner_seen_alive = True
            owner_not_before = None

        if _is_run_journal_finalized(not_before=owner_not_before):
            _send_shutdown_once("cli detected run completion (quiescent and finalized)")
            return pending_quiescent_payload

        if _is_active_owner_positively_dead(sdd_dir, not_before=owner_not_before, health_payload=health_obj):
            # Re-check once after observing death in case the orchestrator exited
            # immediately after writing .finalized.
            if _is_run_journal_finalized(not_before=owner_not_before):
                _send_shutdown_once("cli detected run completion (quiescent and finalized)")
                return pending_quiescent_payload
            logger.warning(
                "run_completion_journal_unfinalized_dead_owner: quiescent board observed, "
                "but orchestrator exited before completing journal finalization",
            )
            _send_shutdown_once("cli detected dead orchestrator before journal finalization")
            return {**pending_quiescent_payload, "journal_finalized": False}

        if (
            finalization_wait_since is not None
            and (mono_now - finalization_wait_since) >= _JOURNAL_FINALIZATION_GRACE_S
        ):
            logger.warning(
                "run_completion_journal_finalization_timed_out after %.0fs: quiescent board observed, "
                "but journal finalization did not complete",
                mono_now - finalization_wait_since,
            )
            _send_shutdown_once("cli journal finalization grace window expired")
            return {**pending_quiescent_payload, "journal_finalized": False}

        if not finalization_wait_logged:
            logger.info(
                "run_completion_waiting_for_journal: quiescent board observed, "
                "waiting up to %.0fs for run_completed journal finalization",
                _JOURNAL_FINALIZATION_GRACE_S,
            )
            finalization_wait_logged = True
        return None

    def _reset_streak(reason: str, **fields: Any) -> None:
        nonlocal gone_since, gone_last_seen, gone_polls, gone_pid
        if gone_polls:
            logger.info(
                "orchestrator_gone_streak_reset after %d observation(s): reason=%s %s",
                gone_polls,
                reason,
                fields,
            )
        gone_since = None
        gone_last_seen = None
        gone_polls = 0
        gone_pid = None

    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        mono = now
        status_payload = server_get("/status")
        health_payload = server_get("/health")
        if not (isinstance(status_payload, dict) and isinstance(health_payload, dict)):
            # Once quiescence has already been observed, the server may exit
            # while the orchestrator finishes flushing its terminal journal
            # event (or after both processes died).
            if pending_quiescent_payload is not None:
                resolved = _resolve_quiescent_finalization(mono, health_payload)
                if resolved is not None:
                    return resolved
            # Not an observation. The window may only be satisfied by time in
            # which a recovery restart was possible and would have been seen,
            # and a server this CLI cannot reach is exactly the state in which
            # bootstrap._restart_spawner refuses to restart the orchestrator.
            _reset_streak("server_unreachable")
        if isinstance(status_payload, dict) and isinstance(health_payload, dict):
            total = int(status_payload.get("total", 0) or 0)
            open_count = int(status_payload.get("open", 0) or 0)
            claimed_count = int(status_payload.get("claimed", 0) or 0)
            agent_count = int(health_payload.get("agent_count", 0) or 0)
            n_incomplete, full_counts = _incomplete_declared_counts(status_payload)
            counts_are_complete = full_counts is not None
            if full_counts is not None:
                # Carry the full histogram with the payload so the caller's
                # health verdict sees in_progress/orphaned too.
                status_payload["task_counts"] = full_counts

            quiescent = _is_quiescent(
                total=total,
                open_count=open_count,
                claimed_count=claimed_count,
                agent_count=agent_count,
                n_incomplete=n_incomplete,
                counts_are_complete=counts_are_complete,
            )
            if not quiescent and open_count == claimed_count == 0 and counts_are_complete and n_incomplete > 0:
                logger.info(
                    "run_not_quiescent: open=0 claimed=0 but %d declared task(s) are still "
                    "non-terminal in the full histogram (in_progress/orphaned are invisible to "
                    "/status) - continuing to wait",
                    n_incomplete,
                )
            if quiescent and _retry_may_still_be_queued(status_payload, full_counts):
                if quiescent_since is None:
                    quiescent_since = mono
                    logger.info(
                        "run_quiescent_pending_retry_confirmation: the board is quiescent but holds a "
                        "failed task, whose retry is queued on a later tick - re-observing for %.0fs",
                        _QUIESCENCE_RETRY_CONFIRM_WINDOW_S,
                    )
                    quiescent = False
                elif mono - quiescent_since < _QUIESCENCE_RETRY_CONFIRM_WINDOW_S:
                    quiescent = False
            elif not quiescent:
                quiescent_since = None

            if not quiescent:
                pending_quiescent_payload = None
                finalization_wait_since = None
                finalization_wait_logged = False
            else:
                pending_quiescent_payload = status_payload
                if finalization_wait_since is None:
                    finalization_wait_since = mono
                    logger.info(
                        "run_completion_detected: total=%d open=%d claimed=%d agent_count=%d",
                        total,
                        open_count,
                        claimed_count,
                        agent_count,
                    )
                resolved = _resolve_quiescent_finalization(mono, health_payload)
                if resolved is not None:
                    return resolved

            # Second terminal state: the orchestrator is gone while declared
            # tasks are still non-terminal (issue #3010: the agent produced no
            # output, its task stayed non-terminal, the orchestrator stopped,
            # and the run reported success).
            #
            # Quiescence cannot cover this: it requires nothing outstanding,
            # which a stuck task never satisfies. Orchestrator liveness is the
            # discriminator that separates it from the STARTUP window, where
            # tasks are also outstanding but the orchestrator is alive (or not
            # yet started) and about to drive them.
            #
            # Once the orchestrator has been seen alive in THIS wait, its
            # pidfile is known to belong to this run, so the mtime guard that
            # protects the startup window is no longer needed.
            liveness, pid = _orchestrator_liveness(
                health_payload,
                pidfile_not_before=None if orchestrator_seen_alive else _CLI_RUN_EPOCH,
            )
            if liveness == LIVENESS_ALIVE:
                orchestrator_seen_alive = True

            terminal_shape = liveness == LIVENESS_GONE and agent_count == 0 and counts_are_complete and n_incomplete > 0
            if not terminal_shape:
                _reset_streak(
                    "not_terminal_shape",
                    liveness=liveness,
                    agent_count=agent_count,
                    incomplete=n_incomplete,
                    complete_counts=counts_are_complete,
                )
            elif gone_since is not None and pid != gone_pid:
                # A different pid means something restarted the orchestrator.
                _reset_streak("pid_changed", was=gone_pid, now=pid)
            elif gone_last_seen is not None and (mono - gone_last_seen) > _ORCHESTRATOR_GONE_MAX_OBSERVATION_GAP_S:
                # Time passed in which this loop was not observing. It cannot
                # count towards a window that exists to bound recovery.
                _reset_streak("observation_gap", gap_s=round(mono - gone_last_seen, 1))

            if terminal_shape:
                if gone_since is None:
                    gone_since = mono
                    gone_pid = pid
                gone_last_seen = mono
                gone_polls += 1
                confirmed_for = mono - gone_since
                if gone_polls >= _ORCHESTRATOR_GONE_CONFIRMATIONS and (
                    confirmed_for >= _ORCHESTRATOR_GONE_CONFIRM_WINDOW_S
                ):
                    logger.warning(
                        "run_ended_with_unfinished_tasks: orchestrator pid=%s observed gone on "
                        "%d consecutive reachable polls over %.0fs monotonic (> the %.0fs "
                        "recovery-supervisor window, so no restart is coming) while %d declared "
                        "task(s) are still non-terminal (total=%d open=%d claimed=%d "
                        "agent_count=%d). Treating this as a terminal, non-healthy verdict "
                        "(issue #3010).",
                        pid,
                        gone_polls,
                        confirmed_for,
                        _ORCHESTRATOR_GONE_CONFIRM_WINDOW_S,
                        n_incomplete,
                        total,
                        open_count,
                        claimed_count,
                        agent_count,
                    )
                    return status_payload
                logger.info(
                    "orchestrator_gone_unconfirmed: pid=%s seen gone on observation %d/%d after "
                    "%.0fs of the %.0fs confirmation window - a recovery restart would still "
                    "pre-empt this",
                    pid,
                    gone_polls,
                    _ORCHESTRATOR_GONE_CONFIRMATIONS,
                    confirmed_for,
                    _ORCHESTRATOR_GONE_CONFIRM_WINDOW_S,
                )
        time.sleep(poll_interval_s)
    if pending_quiescent_payload is not None:
        owner_not_before = None if owner_seen_alive else _CLI_RUN_EPOCH
        if _is_run_journal_finalized(not_before=owner_not_before):
            _send_shutdown_once("cli detected run completion (quiescent and finalized)")
            return pending_quiescent_payload
        logger.warning(
            "run_completion_wait_timed_out_unfinalized after %.0fs: quiescent board observed, "
            "but journal finalization did not complete before wait deadline",
            timeout_s,
        )
        _send_shutdown_once("cli wait deadline expired before journal finalization")
        return {**pending_quiescent_payload, "journal_finalized": False}
    logger.info(
        "run_completion_wait_timed_out after %.0fs: no terminal state observed -- the run is "
        "still in flight in the background. Returning no verdict; callers must not treat this "
        "as a failed run.",
        timeout_s,
    )
    return None


#: How long the exiting CLI waits for the first spawn outcome (roughly one
#: spawner tick plus slack) before detaching without a verdict.
_FIRST_SPAWN_WAIT_S = 10.0
#: Delay between first-spawn outcome polls.
_FIRST_SPAWN_POLL_S = 0.5
#: Consecutive unreachable-server polls before giving up early.
_FIRST_SPAWN_MAX_UNREACHABLE = 3
#: Failed tasks older than this are attributed to a previous run and ignored.
_FIRST_SPAWN_FRESHNESS_S = 300.0


def _await_first_spawn_outcome(
    *,
    timeout_s: float = _FIRST_SPAWN_WAIT_S,
    poll_interval_s: float = _FIRST_SPAWN_POLL_S,
    narrate_wait: bool = False,
    on_poll: Any = None,
) -> tuple[str, str | None]:
    """Briefly poll the task server for the outcome of the first agent spawn.

    The CLI detaches right after bootstrap, so a spawn refusal in the
    background orchestrator would otherwise never reach the terminal and
    ``bernstein run`` would exit 0 with an empty summary (gh-2744).

    A failed task counts only when its failure reason is a spawn failure and
    it completed recently; failed tasks reloaded from a previous run are
    ignored.  Transient spawn failures are given the rest of the window to
    recover before being reported.

    Args:
        timeout_s: Maximum total time to wait for a verdict.
        poll_interval_s: Delay between polls.
        narrate_wait: When True and the first poll does not already produce a
            verdict, show a transient Rich status ("waiting for the first
            agent") while the remaining polls run, clearing it before the
            caller renders its own surface. A fast start -- the first poll
            already reports an agent -- stays silent. Off by default so the
            non-interactive detach branch and ``--quiet`` keep today's
            chatter-free behaviour.
        on_poll: Optional callable invoked on each polling iteration to
            observe task progress before detach.

    Returns:
        ``("spawned", None)`` once at least one agent is live,
        ``("refused", reason)`` when the first spawn attempt failed before
        any agent did work, or ``("unknown", None)`` when no verdict arrived
        within ``timeout_s`` (including an unreachable server).
    """
    deadline = time.monotonic() + timeout_s
    transient_reason: str | None = None
    unreachable_polls = 0

    def _poll_once() -> tuple[str, str | None] | None:
        nonlocal unreachable_polls, transient_reason
        if on_poll is not None:
            try:
                on_poll()
            except Exception as exc:
                if logger.isEnabledFor(logging.DEBUG):
                    logger.warning("on_poll callback failed: %s", exc, exc_info=True)
                else:
                    logger.debug("on_poll callback failed: %s", exc, exc_info=True)
        health = server_get("/health")
        if not isinstance(health, dict):
            unreachable_polls += 1
            if unreachable_polls >= _FIRST_SPAWN_MAX_UNREACHABLE:
                return "unknown", None
            return None
        unreachable_polls = 0
        if int(health.get("agent_count", 0) or 0) > 0:
            return "spawned", None
        failed_page: Any = server_get("/tasks?status=failed&limit=50")
        entries = failed_page.get("tasks", []) if isinstance(failed_page, dict) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            reason = str(entry.get("result_summary") or "")
            if not reason.startswith("Spawn failed"):
                continue
            completed_at = float(entry.get("completed_at") or 0.0)
            if completed_at < time.time() - _FIRST_SPAWN_FRESHNESS_S:
                continue
            if "(transient" in reason:
                # A retry may still succeed - keep polling until deadline.
                transient_reason = reason
                continue
            return "refused", reason
        return None

    # The first poll runs before any narration, so a fast start (the first
    # poll already reports an agent) stays exactly as quiet as it is today.
    first = _poll_once()
    if first is not None:
        return first
    if time.monotonic() >= deadline:
        if transient_reason is not None:
            return "refused", transient_reason
        return "unknown", None

    def _finish_waiting() -> tuple[str, str | None]:
        while True:
            time.sleep(poll_interval_s)
            result = _poll_once()
            if result is not None:
                return result
            if time.monotonic() >= deadline:
                break
        if transient_reason is not None:
            return "refused", transient_reason
        return "unknown", None

    if narrate_wait:
        # Only now is the wait real: tell the operator we are still waiting
        # for the first agent, and clear the indicator before returning.
        with console.status("Waiting for the first agent to register..."):
            return _finish_waiting()
    return _finish_waiting()


def exec_restart() -> None:
    """Re-exec the current process as ``bernstein run`` (full stack restart).

    On macOS/Linux, uses ``os.execv`` which replaces the current process
    image entirely - no orphan.  On Windows, ``os.execv`` does not truly
    replace the process (it spawns a child), so we use ``subprocess.Popen``
    and ``sys.exit`` instead.

    Refuses to run inside a pytest process. A test that hands the dashboard a
    bare ``MagicMock`` gets a truthy ``_restart_on_exit`` - every attribute of
    a bare MagicMock is truthy - so the caller reaches this function and the
    ``os.execv`` below replaces the running pytest process. The run then
    prints no test results and exits 0, which is indistinguishable from a
    pass, and the whole file silently stops protecting anything. Raising here
    turns that into a loud failure in the offending test.
    """
    import subprocess

    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError(
            "exec_restart() refuses to re-exec inside a pytest process "
            "(PYTEST_CURRENT_TEST is set): replacing the process would end the "
            "test run with no results and a zero exit code. Patch "
            "bernstein.cli.run_bootstrap.exec_restart, or give the dashboard "
            "double an explicit falsy _restart_on_exit."
        )

    argv = [sys.executable, "-m", "bernstein.cli.main", "run"]
    if sys.platform == "win32":
        # Windows: execv creates a child process and the parent stays alive,
        # so we spawn explicitly and exit the current process.
        subprocess.Popen(argv, close_fds=True)
        raise SystemExit(0)
    else:
        # Unix: execv replaces the process image - clean restart.
        os.execv(sys.executable, argv)


# ---------------------------------------------------------------------------
# run  (the "one command" Seed UX)
# ---------------------------------------------------------------------------


@click.command("conduct", hidden=True)
@click.argument(
    "plan_file",
    required=False,
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option(
    "--goal",
    default=None,
    help="Inline goal (skips bernstein.yaml).",
)
@click.option(
    "--seed",
    "seed_file",
    default=None,
    help="Path to a custom seed YAML file (default: bernstein.yaml).",
)
@click.option(
    "--port",
    default=8052,
    show_default=True,
    help="Port for the task server.",
)
@click.option(
    "--cells",
    default=1,
    show_default=True,
    help="Number of parallel orchestration cells (1 = single-cell, >1 = MultiCellOrchestrator).",
)
@click.option(
    "--remote",
    is_flag=True,
    default=False,
    help="Bind server to 0.0.0.0 for remote/cluster access (default: 127.0.0.1).",
)
@click.option(
    "--cli",
    default=None,
    type=adapter_cli_choice(),
    help="Force specific CLI agent (overrides auto-detection and config file).",
)
@click.option(
    "--model",
    default=None,
    help="Force specific model (e.g. opus, sonnet, o4-mini; overrides config file).",
)
@click.option(
    "--workflow",
    default=None,
    type=click.Choice(["governed"], case_sensitive=False),
    help="Activate a governed workflow mode (deterministic phase-based execution).",
)
@click.option(
    "--routing",
    default=None,
    type=click.Choice(["static", "bandit", "bandit-shadow"], case_sensitive=False),
    help=(
        "Model routing strategy: 'static' = fixed cascade heuristics (default), "
        "'bandit' = contextual LinUCB bandit that learns cost-quality tradeoffs, "
        "'bandit-shadow' = log bandit decisions without changing live routing."
    ),
)
@click.option(
    "--compliance",
    default=None,
    type=click.Choice(["development", "standard", "regulated"], case_sensitive=False),
    help=(
        "Compliance preset: 'development' = audit + WAL + AI labels, "
        "'standard' = + HMAC chain + governed workflow + approval gates, "
        "'regulated' = + signed WAL + data residency + SBOM + evidence bundle."
    ),
)
@click.option(
    "--container/--no-container",
    default=False,
    help="Run agents inside containers for kernel-level isolation (requires Docker or Podman).",
)
@click.option(
    "--container-image",
    default=None,
    help="Container image for agent execution (default: bernstein-agent:latest). Requires --container.",
)
@click.option(
    "--sandbox",
    default=None,
    type=click.Choice(list(SANDBOX_CHOICES), case_sensitive=False),
    help=(
        "Sandbox backend for agent isolation. Free: worktree, docker, podman. "
        "Paid (require --allow-paid): e2b, modal, daytona, blaxel, runloop, vercel. "
        "Overrides the selector's deterministic precedence; pass nothing to let "
        "the selector pick the cheapest backend that satisfies the manifest."
    ),
)
@click.option(
    "--allow-paid",
    "allow_paid",
    is_flag=True,
    default=False,
    help=(
        "Allow the sandbox selector to consider paid cloud backends "
        "(e2b, modal, daytona, blaxel, runloop, vercel). Off by default so "
        "selector falls back to free backends only. Required when --sandbox "
        "names a paid backend explicitly."
    ),
)
@click.option(
    "--two-phase-sandbox/--no-two-phase-sandbox",
    default=False,
    help=(
        "Codex-style two-phase sandboxed execution: "
        "Phase 1 installs dependencies with network access, "
        "Phase 2 runs the agent with the network fully disabled. "
        "Requires --container."
    ),
)
@click.option(
    "--worker",
    "worker_role",
    default=None,
    help=(
        "Skip manager decomposition and spawn a single agent with this role "
        "(e.g. backend, qa, frontend) directly against the seed goal."
    ),
)
@click.option(
    "--plan-only",
    is_flag=True,
    default=False,
    help="Generate and display the execution plan without running any agents.",
)
@click.option(
    "--from-plan",
    "from_plan",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Load a saved plan file and execute it (skips interactive planning).",
)
@click.option(
    "--auto-approve",
    is_flag=True,
    default=False,
    help="Skip the confirmation prompt before execution.",
)
@click.option(
    "--quiet",
    is_flag=True,
    default=False,
    help="Suppress startup/TUI output and print only the final summary.",
)
@click.option(
    "--skip-gate",
    "skip_gate",
    multiple=True,
    help="Bypass a named quality gate for this run (requires quality_gates.allow_bypass: true).",
)
@click.option(
    "--skip-gate-reason",
    default=None,
    help="Operator-visible reason recorded for quality-gate bypasses.",
)
@click.option(
    "--audit",
    is_flag=True,
    default=False,
    help=(
        "Enable SOC 2 audit mode: append-only HMAC-chained audit log for every "
        "task lifecycle event, with Merkle tree seal on shutdown."
    ),
)
@click.option(
    "--ab-test",
    is_flag=True,
    default=False,
    help="A/B testing mode: spawn two agents with different models for each task.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show scheduling plan without executing: which agent/model/tier each task would be assigned to.",
)
@click.option(
    "--idle",
    is_flag=True,
    default=False,
    help=(
        "GUI-dev mode: force every adapter to ``mock`` and have each spawned "
        "agent sleep for $BERNSTEIN_MOCK_IDLE_MIN_S..MAX_S seconds (defaults: "
        "min=15, max=120) instead of calling an LLM. Zero token spend - used "
        "to populate the web GUI with live state. --idle forces the mock "
        "backend internally (it exports BERNSTEIN_ADAPTER=mock), so no "
        "bernstein.yaml edit is needed. Mutually exclusive with --dry-run."
    ),
)
@click.option(
    "--cprofile",
    "cprofile",
    is_flag=True,
    default=False,
    help=(
        "Profile orchestrator execution with cProfile. Writes .prof binary and .txt report to .sdd/runtime/profiles/."
    ),
)
@click.option(
    "--profile",
    "run_profile",
    default=None,
    type=click.Choice(["airgap", "sovereign"], case_sensitive=False),
    help=(
        "Run profile. 'airgap' = no network egress by default, MCP catalog disabled, "
        "memo store pinned to .sdd/runtime/memo/. 'sovereign' = airgap network posture "
        "plus a signed, chain-anchored residency posture (local storage, offline catalog, "
        "strict EU residency, certified endpoints) that refuses spawns on drift. Combine "
        "with --allow-network to open specific destinations."
    ),
)
@click.option(
    "--allow-network",
    "allow_network",
    multiple=True,
    metavar="HOST|CIDR|HOST:PORT|none|any",
    help=(
        "Allow-list outbound network destinations. May be repeated. "
        "Use 'none' for explicit deny-all (the --profile airgap default), "
        "'any' to opt out of the gate (legacy default)."
    ),
)
@click.option(
    "--permission-profile",
    "permission_profile",
    default=None,
    type=click.Choice(
        ["read-only", "builder", "reviewer", "custom"],
        case_sensitive=False,
    ),
    help=(
        "Per-tool permission profile (roadmap #1318). 'read-only' = review/explore "
        "agents only; 'builder' = write + shell on an allowlist; 'reviewer' = "
        "read + diff only; 'custom' = honour [permissions.custom] in "
        "bernstein.yaml/bernstein.toml. Off by default to preserve existing behaviour."
    ),
)
@click.option(
    "--wait",
    is_flag=False,
    flag_value=str(_RUN_WAIT_DEFAULT_S),
    default=None,
    type=float,
    metavar="[SECONDS]",
    help=(
        "Block until the run reaches a terminal state and exit with its "
        "outcome, keeping the progress output. Takes an optional ceiling in "
        f"seconds (default {_RUN_WAIT_DEFAULT_S:.0f}); a fleet that allows a "
        "run longer than that has to say so. Without it a non-interactive "
        "run detaches once the first agent is up."
    ),
)
@click.option(
    "--task",
    "-t",
    "task_filter",
    default=None,
    metavar="PATTERN",
    help="Run only backlog tasks matching PATTERN (e.g. 'gh-62' or 'mutant-fish').",
)
@click.option(
    "--auto-pr",
    is_flag=True,
    default=False,
    help="Automatically create a GitHub PR when all tasks complete.",
)
@click.option(
    "--activity-log",
    "activity_log_path",
    is_flag=False,
    flag_value=".sdd/logs/activity.log",
    default=None,
    help="Write activity to a log file (default: .sdd/logs/activity.log).",
)
@click.option(
    "--max-cost-usd",
    "max_cost_usd",
    type=float,
    default=None,
    help=(
        "Cost autopilot: hard cap on total run spend in USD. Aggregated "
        "across all agents; orchestrator stops spawning when reached. "
        "Off-by-default (overrides bernstein.yaml ``budget`` and run_config.json)."
    ),
)
@click.option(
    "--budget",
    "budget_spec",
    type=str,
    default=None,
    metavar="SPEC",
    help=(
        "Soft cap on total run spend (issue #1320). Accepts ``5usd``, "
        "``$5``, or ``5.0``. Warns + reroutes to a cheaper model at 80%, "
        "halts new work at 100%. Alias of ``--max-cost-usd`` with friendlier "
        "parsing; both flags set the same env var."
    ),
)
@click.option(
    "--hard-budget",
    "hard_budget_spec",
    type=str,
    default=None,
    metavar="SPEC",
    help=(
        "Hard cap kill switch (issue #1320). Accepts ``10usd``, ``$10``, "
        "or ``10.0``. Independent of ``--budget``: once tripped no new "
        "agent is spawned, no retry."
    ),
)
@click.option(
    "--budget-cap",
    "budget_cap",
    type=float,
    default=None,
    help=(
        "Preflight budget cap in USD. Aborts spawn before the orchestrator "
        "starts when the calibrated p90 of the cost band exceeds the cap. "
        "Distinct from --max-cost-usd / --hard-budget, which are enforced at runtime."
    ),
)
@click.option(
    "--retry-budget",
    "retry_budget_spec",
    type=str,
    default=None,
    metavar="SPEC",
    help=(
        "Criterion-aware retry budget (issue #1352). Accepts "
        "``'3 retries, degrade: coverage>tests>style'``. Each retry "
        "dials down the next criterion rather than burning identical "
        "rerun budget. Validated eagerly; the parsed spec is exported "
        "to ``BERNSTEIN_RETRY_BUDGET_SPEC`` for the orchestrator."
    ),
)
@click.option(
    "--criterion-profile",
    "criterion_profile",
    type=str,
    default=None,
    metavar="PRESET",
    help=(
        "Per-task criterion profile applied to every task in this run (issue "
        "#1346).  A named preset such as 'safety-first', 'speed-first', "
        "'balanced', or 'cost-first'.  Stamps the chosen preset onto each "
        "task's metadata so the router biases model selection accordingly. "
        "Individual tasks may still override by setting "
        "metadata['criterion_profile'] explicitly."
    ),
)
@click.option(
    "--max-blast-radius",
    "max_blast_radius",
    type=click.FloatRange(0.0, 1.0),
    default=None,
    help=(
        "Reversibility gate (#1322): refuse merges whose blast-radius score "
        "exceeds the supplied ceiling [0, 1]. Hard one-way changes (DROP/"
        "DELETE SQL, rm -rf, schema migrations, secrets writes) always "
        "score 1.0. Off by default; existing runs are unaffected."
    ),
)
@click.option(
    "--attach",
    "attach",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    multiple=True,
    default=(),
    help=(
        "Attach an image / diagram to the run (issue #1797). May be repeated "
        "for multiple files. The orchestrator builds a MultiModalContext at "
        "spawn time, records a multimodal.attach event in the audit chain, "
        "and refuses adapters that do not advertise multimodal capability. "
        "Capable adapters: claude, gemini."
    ),
)
@click.option(
    "--fresh",
    "force_fresh",
    is_flag=True,
    default=False,
    help=(
        "Ignore any saved session (.sdd/runtime/session.json) and start from "
        "scratch instead of resuming. Use after a stopped run to force a full "
        "re-plan rather than resuming the prior session (issue #2798)."
    ),
)
@click.option(
    "--refresh-cache",
    "refresh_cache",
    is_flag=True,
    default=False,
    help=(
        "Cache policy bypass (issue #2551): ignore every policy cache hit for "
        "this run, then repopulate the cache with the fresh outputs. Exports "
        "BERNSTEIN_REFRESH_CACHE=1 for the orchestrator; tasks with no declared "
        "cache policy are unaffected."
    ),
)
@click.option(
    "--open-ui",
    "open_ui",
    is_flag=True,
    default=False,
    help="Open the Web GUI in your browser once the local task server is ready.",
)
def run(
    plan_file: Path | None,
    goal: str | None,
    seed_file: str | None,
    port: int,
    cells: int,
    remote: bool,
    cli: str | None,
    model: str | None,
    workflow: str | None,
    routing: str | None,
    compliance: str | None,
    container: bool,
    container_image: str | None,
    two_phase_sandbox: bool,
    worker_role: str | None = None,
    plan_only: bool = False,
    from_plan: Path | None = None,
    auto_approve: bool = False,
    quiet: bool = False,
    wait: float | None = None,
    skip_gate: tuple[str, ...] = (),
    skip_gate_reason: str | None = None,
    audit: bool = False,
    sandbox: str | None = None,
    allow_paid: bool = False,
    ab_test: bool = False,
    dry_run: bool = False,
    idle: bool = False,
    cprofile: bool = False,
    run_profile: str | None = None,
    allow_network: tuple[str, ...] = (),
    permission_profile: str | None = None,
    task_filter: str | None = None,
    auto_pr: bool = False,
    activity_log_path: str | None = None,
    max_cost_usd: float | None = None,
    budget_spec: str | None = None,
    hard_budget_spec: str | None = None,
    budget_cap: float | None = None,
    retry_budget_spec: str | None = None,
    criterion_profile: str | None = None,
    max_blast_radius: float | None = None,
    attach: tuple[Path, ...] = (),
    refresh_cache: bool = False,
    force_fresh: bool = False,
    open_ui: bool = False,
) -> None:
    """Parse bernstein.yaml (or plan file), start the task server, and run agents."""
    try:
        _run_impl(
            plan_file=plan_file,
            goal=goal,
            seed_file=seed_file,
            port=port,
            cells=cells,
            remote=remote,
            cli=cli,
            model=model,
            workflow=workflow,
            routing=routing,
            compliance=compliance,
            container=container,
            container_image=container_image,
            two_phase_sandbox=two_phase_sandbox,
            worker_role=worker_role,
            plan_only=plan_only,
            from_plan=from_plan,
            auto_approve=auto_approve,
            quiet=quiet,
            wait=wait,
            skip_gate=skip_gate,
            skip_gate_reason=skip_gate_reason,
            audit=audit,
            sandbox=sandbox,
            allow_paid=allow_paid,
            ab_test=ab_test,
            dry_run=dry_run,
            idle=idle,
            cprofile=cprofile,
            run_profile=run_profile,
            allow_network=allow_network,
            permission_profile=permission_profile,
            task_filter=task_filter,
            auto_pr=auto_pr,
            activity_log_path=activity_log_path,
            max_cost_usd=max_cost_usd,
            budget_spec=budget_spec,
            hard_budget_spec=hard_budget_spec,
            budget_cap=budget_cap,
            retry_budget_spec=retry_budget_spec,
            criterion_profile=criterion_profile,
            max_blast_radius=max_blast_radius,
            attach=attach,
            refresh_cache=refresh_cache,
            force_fresh=force_fresh,
            open_ui=open_ui,
        )
    except (click.UsageError, SystemExit):
        raise
    except BaseException as exc:
        handle_first_run_exception(exc, verbose=_is_verbose())


def _run_impl(
    *,
    plan_file: Path | None,
    goal: str | None,
    seed_file: str | None,
    port: int,
    cells: int,
    remote: bool,
    cli: str | None,
    model: str | None,
    workflow: str | None,
    routing: str | None,
    compliance: str | None,
    container: bool,
    container_image: str | None,
    two_phase_sandbox: bool,
    worker_role: str | None = None,
    plan_only: bool,
    from_plan: Path | None,
    auto_approve: bool,
    wait: float | None = None,
    quiet: bool,
    skip_gate: tuple[str, ...],
    skip_gate_reason: str | None,
    audit: bool,
    sandbox: str | None,
    allow_paid: bool,
    ab_test: bool,
    dry_run: bool,
    idle: bool,
    cprofile: bool,
    run_profile: str | None,
    allow_network: tuple[str, ...],
    permission_profile: str | None,
    task_filter: str | None,
    auto_pr: bool,
    activity_log_path: str | None,
    max_cost_usd: float | None,
    budget_spec: str | None,
    hard_budget_spec: str | None,
    budget_cap: float | None,
    retry_budget_spec: str | None,
    criterion_profile: str | None,
    max_blast_radius: float | None,
    attach: tuple[Path, ...] = (),
    refresh_cache: bool = False,
    force_fresh: bool = False,
    open_ui: bool = False,
) -> None:
    """Concrete ``run`` implementation; wrapped by :func:`run` for hinting.

    \b
      bernstein run plan.yaml                  # loadable YAML plan (stages + steps)
      bernstein run                            # reads bernstein.yaml
      bernstein run --goal "Build X"           # inline goal
      bernstein run --seed custom.yaml         # custom seed file
      bernstein run --plan-only                # show plan without executing
      bernstein run --from-plan plan.md        # execute a saved plan
      bernstein run --auto-approve             # skip confirmation prompt
      bernstein run --cells 3                  # 3 parallel cells (multi-cell mode)
      bernstein run --remote                   # bind to 0.0.0.0 for cluster access
      bernstein run --cli claude               # force Claude Code agent
      bernstein run --model opus               # force Opus model
      bernstein run --workflow governed        # governed workflow mode
      bernstein run --routing bandit           # contextual bandit routing (learns over time)
      bernstein run --routing bandit-shadow    # log bandit decisions without changing live routing
      bernstein run --compliance standard      # compliance mode (development/standard/regulated)
      bernstein run --container                # run agents in containers
      bernstein run --sandbox docker           # run agents in Docker sandbox
      bernstein run --container --two-phase-sandbox  # two-phase sandboxed execution
      bernstein run --audit                    # SOC 2 audit mode (HMAC-chained log + Merkle seal)
      bernstein run --max-cost-usd 1.50        # hard cap total run spend at $1.50
      bernstein run plan.yaml --budget 5usd --hard-budget 10usd  # soft + hard caps (#1320)
      bernstein run --budget-cap 5.00          # abort spawn if preflight p90 > $5
    """
    # Opt-in operator observability (spec 2026-05-17).  Defaults to off.
    # Prints the one-time notice and emits first_run_* events around the
    # body.  Fail-closed: any internal failure is swallowed.
    with suppress(Exception):
        from bernstein.core.telemetry.wire import maybe_print_first_run_notice

        maybe_print_first_run_notice()

    # ``--from-plan`` on a YAML plan: the file carries stages and steps, so run
    # it exactly like the positional plan file instead of reducing it to a goal
    # and re-decomposing (which dropped every step, model pin and dependency).
    if plan_file is None and from_plan is not None and from_plan.suffix.lower() in _YAML_PLAN_SUFFIXES:
        _staged_config = _stage_yaml_from_plan(from_plan)
        plan_file, from_plan = from_plan, None
        if cli is None:
            cli = _staged_config.cli
        if budget_spec is None and max_cost_usd is None:
            budget_spec = _staged_config.budget

    _telemetry_first_run_timer: Any = None
    try:
        from bernstein.core.telemetry.wire import FirstRunTimer

        _telemetry_first_run_timer = FirstRunTimer()
        _telemetry_first_run_timer.__enter__()
    except Exception:
        _telemetry_first_run_timer = None

    # Issue #1346: validate the run-level criterion profile early so a
    # typo aborts the run before agents spawn.  The resolved name is
    # propagated to spawning code via an env var so child processes
    # pick it up without threading another argument through the
    # orchestrator bootstrap surface.
    if criterion_profile is not None:
        from bernstein.core.routing.criterion_profile import (
            CriterionProfileError,
            resolve,
        )

        try:
            resolve(criterion_profile)
        except CriterionProfileError as exc:
            raise click.UsageError(f"--criterion-profile {criterion_profile!r}: {exc}") from None
        os.environ["BERNSTEIN_RUN_CRITERION_PROFILE"] = criterion_profile

    # Issue #1797: capability-gate ``--attach`` BEFORE any process is
    # launched. When the operator selected an adapter that does not
    # advertise multimodal capability, surface a structured error that
    # names capable adapters instead of spawning the run and failing
    # mid-flight.
    if attach:
        from bernstein.core.agents.multimodal_attestation import (
            CapabilityRefusal,
            refuse_when_incapable,
        )

        # ``cli`` may be ``None`` (auto-detect) or "auto". When the
        # operator has not pinned an adapter, only refuse if every
        # candidate is incapable; with "claude" / "gemini" auto-detect
        # is allowed.
        explicit_adapter = (cli or "").strip().lower()
        if explicit_adapter and explicit_adapter not in {"", "auto"}:
            try:
                refuse_when_incapable(
                    adapter_name=explicit_adapter,
                    attachments=[str(p) for p in attach],
                )
            except CapabilityRefusal as exc:
                raise click.UsageError(f"--attach requires a multimodal-capable adapter. {exc!s}") from None
        # Stash the attachments for downstream consumers via env var so
        # the orchestrator subprocess can pick them up without
        # additional argument threading.
        os.environ["BERNSTEIN_RUN_ATTACHMENTS"] = os.pathsep.join(str(p) for p in attach)

    # Issue #1320: ``--budget`` is the friendlier alias of ``--max-cost-usd``
    # and shares the same env var. When both are set, the operator's
    # explicit ``--max-cost-usd`` wins for backward compat.
    budget_value = _parse_budget_spec(budget_spec)
    if budget_value is not None and max_cost_usd is None:
        max_cost_usd = budget_value
    hard_budget_usd = _parse_budget_spec(hard_budget_spec)
    # Issue #1352: validate the criterion-aware retry budget eagerly so
    # the operator sees parse errors before any process is spawned.  The
    # parsed budget itself is reconstructed by the orchestrator from the
    # env var; we only need to confirm the spec is well-formed here.
    if retry_budget_spec is not None:
        from bernstein.core.cost.retry_budget import (
            RetryBudgetError,
            parse_retry_budget_spec,
        )

        try:
            parse_retry_budget_spec(retry_budget_spec)
        except (RetryBudgetError, ValueError) as exc:
            raise click.UsageError(f"invalid --retry-budget value: {exc}") from exc
        os.environ["BERNSTEIN_RETRY_BUDGET_SPEC"] = retry_budget_spec
    # Issue #2551: --refresh-cache bypasses policy cache hits for this run and
    # repopulates. Exported so the orchestrator's cache boundary reads it via
    # ``bernstein.core.persistence.cache_policy.refresh_requested``. Tasks with
    # no declared policy are unaffected.
    if refresh_cache:
        os.environ["BERNSTEIN_REFRESH_CACHE"] = "1"
    # Print the startup banner unless the parent ``cli()`` group already
    # rendered the premium splash for this invocation. Regressed by commit
    # 1e5c13013 ("fix: ... double banner ..."), which mistakenly removed the
    # call assuming cli() always printed it -- cli() actually early-returns
    # for subcommand invocations, so `bernstein run` lost the banner entirely.
    ctx = click.get_current_context(silent=True)
    if ctx is None or not (ctx.obj and ctx.obj.get("_BANNER_PRINTED")):
        print_startup_banner()

    # Set process title so orchestrator is visible in Activity Monitor / ps
    with suppress(ImportError):
        import setproctitle

        setproctitle.setproctitle("bernstein: orchestrator")

    from bernstein.core.bootstrap import (  # pyright: ignore[reportUnknownVariableType]
        bootstrap_from_goal,
        bootstrap_from_seed,
    )
    from bernstein.core.seed import SeedError

    _propagate_env_flags(
        profile=cprofile,
        workflow=workflow,
        routing=routing,
        compliance=compliance,
        sandbox=sandbox,
        container=container,
        container_image=container_image,
        two_phase_sandbox=two_phase_sandbox,
        quiet=quiet,
        task_filter=task_filter,
        auto_pr=auto_pr,
        activity_log_path=activity_log_path,
        audit=audit,
        max_cost_usd=max_cost_usd,
        hard_budget_usd=hard_budget_usd,
        allow_paid=allow_paid,
        permission_profile=permission_profile,
        max_blast_radius=max_blast_radius,
    )

    # One config read feeds both the enforced network policy and the attested
    # posture, so the two cannot describe different versions of the file.
    _run_workdir = Path.cwd()
    _sovereign_snapshot = _sovereign_config_snapshot(run_profile=run_profile, workdir=_run_workdir)
    _install_profile_network_policy(
        run_profile=run_profile,
        allow_network=allow_network,
        workdir=_run_workdir,
        config_snapshot=_sovereign_snapshot,
    )
    _activate_sovereign_profile(
        run_profile=run_profile,
        workdir=_run_workdir,
        config_snapshot=_sovereign_snapshot,
    )

    _configure_quality_gate_bypass(
        goal=goal,
        seed_file=seed_file,
        skip_gate=skip_gate,
        skip_gate_reason=skip_gate_reason,
    )

    # --idle: GUI-development mode - force mock adapter + idle behavior on every spawn.
    if idle:
        if dry_run:
            raise click.UsageError("--idle and --dry-run are mutually exclusive.")
        os.environ["BERNSTEIN_MOCK_IDLE"] = "1"
        # Force mock adapter regardless of seed/config. ``cli`` is the
        # already-bound override forwarded into bootstrap; if not set, we
        # inject "mock" so the seed's adapter pick is overridden.
        if cli is None:
            cli = "mock"
        # Export the resolved adapter into the env so the orchestrator
        # subprocess (spawned via Popen later in bootstrap) honours the mock
        # backend.  Without this, the orchestrator's argparse default would
        # fall back to ``--adapter claude`` and quietly burn real tokens.
        os.environ["BERNSTEIN_ADAPTER"] = cli
        click.echo(
            "Bernstein --idle mode: every agent will be spawned via the mock adapter and sleep "
            "BERNSTEIN_MOCK_IDLE_MIN_S..MAX_S seconds (default 15-120). Zero LLM spend."
        )

    # --dry-run: show scheduling plan without executing
    if dry_run:
        _show_dry_run_plan(
            workdir=Path.cwd(),
            plan_file=plan_file,
            goal=goal,
            seed_file=seed_file,
            model_override=model,
            cli=cli,
        )
        return

    workdir = Path.cwd()
    if not plan_only:
        # Fail fast when agent merges would target the repository default
        # branch (gh-2756): without this every agent does its work and the
        # spawner merge guard then silently discards it at reap time.
        # Applies only to modes that merge agent work back -- --dry-run
        # returned above and --plan-only skips this block.
        _abort_if_default_branch_merge_target(workdir)
        # Validate the seed before estimating cost (issue #2785): a seed the
        # run would reject must not first print an estimate "at sonnet
        # pricing", and the estimate must reflect the validated seed's
        # effective default model rather than the sonnet fallback. Only seed
        # mode is validated here; inline-goal, --plan-file and --from-plan
        # runs carry no seed to validate at this point.
        validated_seed = None
        if goal is None and plan_file is None and from_plan is None:
            validated_seed = validate_seed_or_exit(seed_file)
        _abort_if_no_cli_adapter(
            cli=cli,
            seed=validated_seed,
            plan_file=plan_file or from_plan,
        )
        estimate = _estimate_run_preview(
            workdir=workdir,
            plan_file=plan_file,
            goal=goal,
            seed_file=seed_file,
            model_override=model,
            seed=validated_seed,
        )
        _emit_preflight_runtime_warnings(
            workdir=workdir,
            estimate=estimate,
            auto_approve=auto_approve,
            quiet=quiet,
            plan_approval_follows=not auto_approve,
            budget_cap=budget_cap,
        )

    # --plan-only: render the plan this run would execute, then exit.
    #
    # This block runs ahead of the --plan-file / --from-plan dispatch below.
    # The flag is a property of the run, not of how the plan was supplied: with
    # a positional plan file the dispatch called bootstrap_from_goal and
    # returned before the flag was ever consulted, so ``bernstein run plan.yaml
    # --plan-only`` started a server, spawned an agent, created a worktree and
    # reached the merge path (gh-3255).
    if plan_only:
        from bernstein.core.plan_approval import configure_plan_models, create_plan
        from bernstein.core.plan_builder import PlanBuilder

        # --plan-only previews the run without reading a seed here, so there
        # is no role policy to apply; the explicit None keeps the required
        # positional honest rather than letting the panel fall back to the
        # complexity default for the model.
        configure_plan_models(
            None,
            default_model=model,
            default_cli=cli,
        )

        rerun_hint: str | None = None

        if plan_file is not None:
            if worker_role:
                # The same refusal the executing path raises: --worker bypasses
                # manager decomposition, so there is nothing here to preview.
                raise click.UsageError("--worker requires a seed file; it is not supported with --plan-file.")
            try:
                tasks = load_plan_from_yaml(plan_file)
                _resolve_depends_on(tasks)
                try:
                    import yaml as _yaml

                    plan_data = _yaml.safe_load(plan_file.read_text(encoding="utf-8"))
                    loaded_goal = plan_data.get("name", str(plan_file))
                except Exception:
                    loaded_goal = str(plan_file)
            except Exception as exc:
                click.echo(f"Failed to load plan file: {exc}", err=True)
                raise SystemExit(1) from exc

            console.print(f"[dim]Loaded plan from:[/dim] {plan_file}")
            console.print(f"[dim]Plan name:[/dim] {loaded_goal}")
            plan_obj = create_plan(loaded_goal, tasks)
            # Not --from-plan: that path reads only the ``**Goal:**`` line out
            # of the saved markdown and re-decomposes from the plan name, which
            # silently drops every task just previewed.
            rerun_hint = f"bernstein run {plan_file}"
        else:
            if from_plan is not None:
                try:
                    goal = _load_plan_goal(from_plan)
                    console.print(f"[dim]Loaded plan from:[/dim] {from_plan}")
                    console.print(f"[dim]Goal:[/dim] {goal[:100]}")
                except (ValueError, OSError) as exc:
                    click.echo(f"Failed to load plan: {exc}", err=True)
                    raise SystemExit(1) from exc
            effective_goal, team = _resolve_goal_and_team(workdir, goal, seed_file)
            plan_obj, tasks = _build_synthetic_plan(effective_goal, team)

        builder = PlanBuilder(plan_obj, tasks)
        md = builder.render_to_markdown()

        from rich.markdown import Markdown

        console.print(Markdown(md))

        saved_plan = _save_plan_markdown(md, workdir)
        console.print(f"\n[dim]Plan saved to:[/dim] {saved_plan}")
        console.print(f"[dim]Execute with:[/dim] {rerun_hint or f'bernstein run --from-plan {saved_plan}'}")
        return

    # --plan_file: loadable YAML plan (stages + steps)
    if plan_file is not None:
        try:
            tasks = load_plan_from_yaml(plan_file)
            _resolve_depends_on(tasks)
            # Create a synthetic goal from the plan name
            try:
                import yaml as _yaml

                plan_data = _yaml.safe_load(plan_file.read_text(encoding="utf-8"))
                goal = plan_data.get("name", str(plan_file))
            except Exception:
                goal = str(plan_file)

            console.print(f"[dim]Loaded plan from:[/dim] {plan_file}")
            console.print(f"[dim]Plan name:[/dim] {goal}")
            loaded_goal = goal or str(plan_file)

            if worker_role:
                # Fail loudly instead of silently running full manager
                # decomposition, which is exactly what the flag exists
                # to bypass.
                raise click.UsageError("--worker requires a seed file; it is not supported with --plan-file.")

            with _make_profile_ctx(cprofile, workdir), _quiet_bootstrap_console(quiet):
                bootstrapped = bootstrap_from_goal(
                    goal=loaded_goal,
                    workdir=workdir,
                    port=port,
                    cells=cells,
                    cli=cli or "auto",
                    model=model,
                    tasks=tasks,
                    ab_test=ab_test,
                    force_fresh=force_fresh,
                    open_ui=open_ui,
                )
                persist_server_port(port, workdir)

            _finalize_run_output(quiet=quiet, wait=wait, seed=bootstrapped.seed)
            return
        except BernsteinFirstRunError:
            # Already carries a structured category and exit code; let the
            # outer first-run guard render its hint instead of flattening it
            # into a generic "failed to load plan file" message.
            raise
        except Exception as exc:
            click.echo(f"Failed to load plan file: {exc}", err=True)
            raise SystemExit(1) from exc

    # --from-plan: load goal from saved plan file, override inline goal
    elif from_plan is not None:
        try:
            goal = _load_plan_goal(from_plan)
            console.print(f"[dim]Loaded plan from:[/dim] {from_plan}")
            console.print(f"[dim]Goal:[/dim] {goal[:100]}")
        except (ValueError, OSError) as exc:
            click.echo(f"Failed to load plan: {exc}", err=True)
            raise SystemExit(1) from exc

    # Confirmation prompt before execution (skip with --auto-approve)
    if not auto_approve and not _confirm_run(goal=goal, seed_file=seed_file, model_override=model, cli_override=cli):
        return

    if goal is not None:
        # Inline goal mode -- no YAML needed
        if worker_role:
            # Fail loudly instead of silently running full manager
            # decomposition, which is exactly what the flag exists to
            # bypass.
            raise click.UsageError("--worker requires a seed file; it is not supported with an inline goal.")
        try:
            with _make_profile_ctx(cprofile, workdir), _quiet_bootstrap_console(quiet):
                bootstrapped = bootstrap_from_goal(
                    goal=goal,
                    workdir=workdir,
                    port=port,
                    cells=cells,
                    cli=cli or "auto",  # Default to "auto" if not specified
                    model=model,
                    force_fresh=force_fresh,
                    open_ui=open_ui,
                )
                persist_server_port(port, workdir)
        except RuntimeError as exc:
            from bernstein.cli.errors import bootstrap_failed

            bootstrap_failed(exc).print()
            raise SystemExit(1) from exc
        _finalize_run_output(quiet=quiet, wait=wait, seed=bootstrapped.seed)
        return

    # Seed file mode
    if seed_file is not None:
        path = Path(seed_file)
    else:
        found = find_seed_file()
        if found is not None:
            path = found
        else:
            from bernstein.cli.errors import no_seed_or_goal

            no_seed_or_goal().print()
            raise SystemExit(1)

    if not quiet:
        console.print(f"[dim]Using seed file:[/dim] {path}")
    try:
        # CLI --cells overrides seed file value when explicitly set (cells > 1)
        cli_cells: int | None = cells if cells > 1 else None
        with _make_profile_ctx(cprofile, workdir), _quiet_bootstrap_console(quiet):
            bootstrapped = bootstrap_from_seed(
                seed_path=path,
                workdir=workdir,
                port=port,
                cells=cli_cells,
                remote=remote,
                cli=cli,
                model=model,
                worker_role=worker_role,
                force_fresh=force_fresh,
                open_ui=open_ui,
            )
            persist_server_port(port, workdir)
    except SeedError as exc:
        from bernstein.cli.errors import seed_parse_error

        seed_parse_error(exc).print()
        raise SystemExit(1) from exc
    except RuntimeError as exc:
        from bernstein.cli.errors import bootstrap_failed

        bootstrap_failed(exc).print()
        raise SystemExit(1) from exc

    _finalize_run_output(quiet=quiet, wait=wait, seed=bootstrapped.seed)

    # Close the first-run timer (spec 2026-05-17).  Fail-closed.
    if _telemetry_first_run_timer is not None:
        import contextlib as _contextlib

        with _contextlib.suppress(Exception):
            _telemetry_first_run_timer.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# start  (legacy, kept for backward compat)
# ---------------------------------------------------------------------------


@click.command("start")
@click.argument("goal", required=False, default=None)
@click.option(
    "--seed-file",
    default="bernstein.yaml",
    show_default=True,
    help="YAML seed file to read goal/tasks from (used when GOAL is not given).",
)
@click.option(
    "--port",
    default=8052,
    show_default=True,
    help="Port for the task server.",
)
def start(goal: str | None, seed_file: str, port: int) -> None:
    """Start server and spawn manager (legacy alias of 'run')."""
    try:
        _start_impl(goal, seed_file, port)
    except (click.UsageError, SystemExit):
        raise
    except BaseException as exc:
        handle_first_run_exception(exc, verbose=_is_verbose())


def _start_impl(goal: str | None, seed_file: str, port: int) -> None:
    """Concrete ``start`` implementation; wrapped by :func:`start` for hinting."""
    print_banner()

    with suppress(ImportError):
        import setproctitle

        setproctitle.setproctitle("bernstein: orchestrator")

    from bernstein.core.bootstrap import (  # pyright: ignore[reportUnknownVariableType]
        bootstrap_from_goal,
        bootstrap_from_seed,
    )
    from bernstein.core.seed import SeedError

    workdir = Path.cwd()

    if goal:
        try:
            bootstrap_from_goal(goal=goal, workdir=workdir, port=port)
        except RuntimeError as exc:
            from bernstein.cli.errors import bootstrap_failed

            bootstrap_failed(exc).print()
            raise SystemExit(1) from exc
    else:
        path = Path(seed_file)
        if not path.exists():
            from bernstein.cli.errors import no_seed_file

            no_seed_file(seed_file).print()
            raise SystemExit(1)
        try:
            bootstrap_from_seed(seed_path=path, workdir=workdir, port=port)
        except SeedError as exc:
            from bernstein.cli.errors import seed_parse_error

            seed_parse_error(exc).print()
            raise SystemExit(1) from exc
        except RuntimeError as exc:
            from bernstein.cli.errors import bootstrap_failed

            bootstrap_failed(exc).print()
            raise SystemExit(1) from exc
    _show_run_summary()


@click.command("serve")
@click.option(
    "--host",
    "bind_host",
    default=None,
    help=(
        "Interface to bind. Defaults to $BERNSTEIN_BIND_HOST, else 127.0.0.1. "
        "Use 0.0.0.0 to expose a central/coordinator node to other cluster hosts."
    ),
)
@click.option(
    "--port",
    default=8052,
    show_default=True,
    type=int,
    help="Port for the task server.",
)
@click.option(
    "--log-level",
    "log_level",
    default="info",
    show_default=True,
    help="Uvicorn log level.",
)
def serve(bind_host: str | None, port: int, log_level: str) -> None:
    """Run the task server in the foreground until stopped.

    Unlike ``bernstein run`` / ``bernstein start`` - which detach the task
    server as a background process and return - ``serve`` runs the server
    in-process and blocks until it receives SIGINT/SIGTERM. This keeps the
    process alive as PID 1 inside a container, so the published image can host a
    long-lived central/coordinator node whose ``/health`` endpoint stays
    reachable for the lifetime of the container.

    Set ``BERNSTEIN_BIND_HOST=0.0.0.0`` (or pass ``--host 0.0.0.0``) and
    ``BERNSTEIN_CLUSTER_ENABLED=1`` before start to bind all interfaces and
    expose cluster endpoints to other nodes.
    """
    import uvicorn

    from bernstein.core.server.dashboard_tokens import is_loopback_host

    host = bind_host or os.environ.get("BERNSTEIN_BIND_HOST", "127.0.0.1")
    # Keep the cluster config's advertised bind host aligned with the socket we
    # actually bind, and pin single-worker mode - the TaskStore is
    # single-process and multi-worker mode corrupts JSONL / double-claims tasks.
    os.environ["BERNSTEIN_BIND_HOST"] = host
    os.environ["BERNSTEIN_LOOPBACK_HOST_GUARD"] = "1" if is_loopback_host(host) else "0"
    os.environ.setdefault("BERNSTEIN_WORKERS", "1")

    console.print(f"[green]Task server (foreground):[/green] http://{host}:{port}/  (Ctrl-C or SIGTERM to stop)")
    # In-process, blocking run against the same ASGI app the detached path
    # launches (server_launch._start_server). No start_new_session detach here:
    # the CLI process stays in the foreground so a container's PID 1 lives.
    uvicorn.run("bernstein.core.server:app", host=host, port=port, log_level=log_level)
