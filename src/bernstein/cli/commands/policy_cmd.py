"""CLI commands for policy-as-code audits."""

from __future__ import annotations

import subprocess
from pathlib import Path

import click

from bernstein.core.policy_engine import PolicySubject, build_policy_diff, load_policy_engine


@click.group("policy")
def policy_group() -> None:
    """Inspect and run policy-as-code checks."""


@policy_group.command("check")
def check_policies() -> None:
    """Run YAML/Rego policies against the current repository diff."""

    workdir = Path.cwd()
    engine = load_policy_engine(workdir)
    if engine is None:
        click.echo("No policies configured.")
        return

    subject = PolicySubject(
        id="manual",
        title="Manual policy audit",
        description="Manual policy audit from bernstein policy check.",
        role="manual",
    )
    try:
        diff = build_policy_diff(workdir)
    except subprocess.TimeoutExpired as exc:
        raise click.ClickException("Timed out reading the repository diff for policy checks.") from exc
    except OSError as exc:
        raise click.ClickException(f"Could not read the repository diff for policy checks: {exc}") from exc
    violations = engine.check(subject, diff)
    if not violations:
        click.echo("Policy check passed.")
        return

    for violation in violations:
        prefix = "BLOCK" if violation.blocked else "WARN"
        click.echo(f"[{prefix}] {violation.policy_name}: {violation.detail}")

    if any(violation.blocked for violation in violations):
        raise click.ClickException("Policy violations blocked the audit.")
