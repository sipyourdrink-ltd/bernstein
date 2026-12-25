"""Async quality gate runner with incremental execution and cached reports."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import re
import shlex
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.quality.gate_commands import (
    GateRunnerCommandsMixin,
    _module_name_from_path,
    _resolve_import_from,
)
from bernstein.core.quality.gate_pipeline import (
    COMMAND_ERROR_PREFIX as _COMMAND_ERROR_PREFIX,
)
from bernstein.core.quality.gate_pipeline import (
    INCONCLUSIVE_REASONS,
    VALID_GATE_NAMES,
    GatePipelineStep,
    GateReport,
    GateStatus,
    VerificationScope,
    build_default_pipeline,
    normalize_gate_condition,
)
from bernstein.core.quality.gate_pipeline import (
    NO_PYTHON_FILES as _NO_PYTHON_FILES,
)
from bernstein.core.quality.gate_pipeline import (
    TIMED_OUT_PREFIX as _TIMED_OUT_PREFIX,
)

# Explicitly re-exported: `gate_plugins` and other callers import `GateResult`
# through this module rather than from `gate_pipeline`, and a plain `import`
# is not a re-export under `--no-implicit-reexport` (issue #5395).
from bernstein.core.quality.gate_pipeline import GateResult as GateResult
from bernstein.core.quality.gate_pipeline import (
    is_dep_file as _is_dep_file,
)
from bernstein.core.quality.run_config_gate import check_paths
from bernstein.core.quality.test_expansion import find_uncovered_source_modules
from bernstein.core.telemetry import start_span

#: A runner that could not START, in the two shapes the platform reports it.
#:
#: 127 is the shell's answer, and it is what the lint, import-cycle and complexity gates already
#: read. `python -m <missing>` does not use it: it exits 1 and puts the module name on stderr. So a
#: gate whose command is a `-m` invocation never matched the exit-code rule, and reported "the tool
#: is not installed" with the same status as "your code failed the gate" (#5869).
#:
#: Matched on the message as well as the code, because those two shapes are what a caller's
#: `dead_code_command` can produce, and neither of them is a finding about the code under test.
_MISSING_COMMAND = re.compile(
    # `<interp>: No module named <name>` -- `python -m <missing>`, which exits
    # 1 with the unquoted name on a line prefixed by the interpreter path.
    # Distinguished from `ModuleNotFoundError: No module named '<name>'`,
    # which is an import failure *inside* a script that did run; that one is
    # a finding about the code, not about whether the tool exists.
    r"^(?!ModuleNotFoundError)\S.*: No module named [\w.]+[ \t\r]*$"
    r"|command not found"
    r"|is not recognized as an internal",
    re.IGNORECASE | re.MULTILINE,
)


def _command_is_missing(exit_code: int, detail: str) -> bool:
    """Whether the command never ran, as opposed to running and reporting something."""
    return exit_code == 127 or _MISSING_COMMAND.search(detail) is not None


if TYPE_CHECKING:
    from collections.abc import Iterable

    from bernstein.core.models import Task
    from bernstein.core.quality.comment_quality import DocstyleKind
    from bernstein.core.quality.gate_plugins import GatePluginRegistry
    from bernstein.core.quality.quality_gates import QualityGatesConfig

logger = logging.getLogger(__name__)

# Re-export for backward compatibility (some modules import from gate_runner).
LEGACY_PYTHON_CONDITION = "changed_files.any('.py')"


def _effective_base_ref(workdir: Path, base_ref: str) -> str:
    """Return *base_ref*, or the run branch when *base_ref* names no commit in *workdir*.

    Agent worktrees fork from the branch checked out in *workdir* and merge back
    into it. A configured base that does not exist in the repository (the default
    ``main`` where the trunk is ``master``, or a run on a branch of its own) made
    every diff against it fail; changed files went unresolved and the PII/DLP gates
    read the whole tree, so text already on the branch blocked every merge.
    """
    from bernstein.core.git.git_basic import current_branch

    try:
        probe = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"],
            cwd=workdir,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return base_ref
    if probe.returncode == 0:
        return base_ref
    branch = current_branch(workdir)
    if branch is None:
        return base_ref
    logger.info(
        "Quality gate base %r does not exist in %s; diffing against the run branch %r", base_ref, workdir, branch
    )
    return branch


class GateRunner:
    """Run a configured quality-gate pipeline for one task.

    Args:
        config: Quality gates configuration.
        workdir: Repository root containing ``.sdd``.
        base_ref: Git base ref for incremental diff fallback.
    """

    def __init__(self, config: QualityGatesConfig, workdir: Path, *, base_ref: str = "main") -> None:
        self._config = config
        self._workdir = workdir
        self._base_ref = _effective_base_ref(workdir, base_ref)
        self._cache_lock = threading.Lock()
        self._cache_loaded = False
        self._cache_entries: dict[str, dict[str, Any]] = {}
        self._changed_files_resolved = True
        self._gate_plugin_registry: GatePluginRegistry | None = None

    async def run_all(
        self,
        task: Task,
        run_dir: Path,
        *,
        skip_gates: Iterable[str] | None = None,
        bypass_reason: str | None = None,
    ) -> GateReport:
        """Run the configured gate pipeline and persist a per-task report."""
        started = time.perf_counter()
        skip_set = {gate.strip() for gate in skip_gates or () if gate.strip()}
        if skip_set and not self._config.allow_bypass:
            raise ValueError("quality gate bypass is disabled by configuration")

        resolved_changed_files = await asyncio.to_thread(self._resolve_changed_files_sync, task, run_dir)
        self._changed_files_resolved = resolved_changed_files is not None
        changed_files = sorted(resolved_changed_files or [])
        pipeline = self._resolve_pipeline()
        if self._config.pipeline is None and not any(s.name == "fix_proof" for s in pipeline):
            from bernstein.core.quality.fix_proof import is_bug_fix_task, is_fix_proof_enabled

            if is_bug_fix_task(task) and is_fix_proof_enabled(self._config, task):
                pipeline = [*pipeline, GatePipelineStep(name="fix_proof", required=True, condition="any_changed")]

        # Run auto_format steps first (they modify files) before parallel gates.
        format_steps = [s for s in pipeline if s.name == "auto_format"]
        other_steps = [s for s in pipeline if s.name != "auto_format"]

        format_results: list[GateResult] = [
            await self._run_step(
                step,
                task,
                run_dir,
                changed_files,
                skip_set=skip_set,
                bypass_reason=bypass_reason,
            )
            for step in format_steps
        ]

        other_results = list(
            await asyncio.gather(
                *[
                    self._run_step(
                        step,
                        task,
                        run_dir,
                        changed_files,
                        skip_set=skip_set,
                        bypass_reason=bypass_reason,
                    )
                    for step in other_steps
                ]
            )
        )
        results = format_results + other_results
        report = GateReport(
            task_id=task.id,
            overall_pass=all(not result.blocked for result in results),
            total_duration_ms=int((time.perf_counter() - started) * 1000),
            gates_run=[result.name for result in results],
            results=results,
            changed_files=changed_files,
            cache_hits=sum(1 for result in results if result.cached),
        )
        await asyncio.to_thread(self._persist_report_sync, report)
        return report

    async def run_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run one gate step and return its structured result."""
        cache_key = await asyncio.to_thread(self._make_cache_key_sync, step, run_dir, changed_files)
        if cache_key is not None:
            cached_result = await asyncio.to_thread(self._get_cached_result_sync, cache_key)
            if cached_result is not None:
                cached_result.cached = True
                return cached_result

        started = time.perf_counter()
        with start_span(
            "quality_gate.execute",
            {
                "task.id": task.id,
                "quality_gate.name": step.name,
                "quality_gate.required": step.required,
            },
        ) as span:
            result = await self._execute_gate(step, task, run_dir, changed_files)
            result.duration_ms = int((time.perf_counter() - started) * 1000)
            if span is not None:
                span.set_attribute("quality_gate.status", result.status)
                span.set_attribute("quality_gate.blocked", result.blocked)
                span.set_attribute("quality_gate.cached", result.cached)
                span.set_attribute("quality_gate.duration_ms", result.duration_ms)

        # Cache terminal verdicts. ``"inconclusive"`` is also a terminal
        # verdict (the runner cannot resolve it without operator action),
        # so the cache key must include it — otherwise a flaky runner
        # would loop through a re-run cycle without ever converging on a
        # reproducible verdict (issue #4181).
        if cache_key is not None and result.status in {
            "pass",
            "fail",
            "skipped",
            "inconclusive",
        }:
            await asyncio.to_thread(self._store_cached_result_sync, cache_key, result)
        return result

    async def _run_step(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
        changed_files: list[str],
        *,
        skip_set: set[str],
        bypass_reason: str | None,
    ) -> GateResult:
        if step.name in skip_set:
            return GateResult(
                name=step.name,
                status="bypassed",
                required=step.required,
                blocked=False,
                cached=False,
                duration_ms=0,
                details=bypass_reason or "Bypassed via CLI.",
                metadata={"reason": bypass_reason or "", "actor": "cli"},
            )
        if not self._condition_matches(step.condition, changed_files):
            return GateResult(
                name=step.name,
                status="skipped",
                required=step.required,
                blocked=False,
                cached=False,
                duration_ms=0,
                details=f"Skipped because condition {step.condition!r} was not met.",
                metadata={},
            )
        return await self.run_gate(step, task, run_dir, changed_files)

    async def _execute_lint_gate(
        self,
        step: GatePipelineStep,
        _task: Task,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        command = self._lint_command(step, changed_files)
        if command is None:
            return self._skipped(step, _NO_PYTHON_FILES)
        return await self._run_command_gate(
            step,
            command,
            run_dir,
            self._config.timeout_s,
            pass_detail="no lint violations",
        )

    async def _execute_type_check_gate(
        self,
        step: GatePipelineStep,
        _task: Task,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        command = self._type_check_command(step, changed_files)
        if command is None:
            return self._skipped(step, _NO_PYTHON_FILES)
        return await self._run_command_gate(
            step,
            command,
            run_dir,
            self._config.timeout_s,
            pass_detail="no type errors",
        )

    async def _execute_security_scan_gate(
        self,
        step: GatePipelineStep,
        _task: Task,
        run_dir: Path,
        _changed_files: list[str],
    ) -> GateResult:
        command = self._optional_command("security_scan", step.command_override)
        if command is None:
            return self._skipped(step, "No security scan command configured.")
        return await self._run_command_gate(
            step,
            command,
            run_dir,
            self._config.timeout_s,
            pass_detail="no security issues found",
        )

    async def _execute_scan_gate(
        self,
        step: GatePipelineStep,
        _task: Task,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        from bernstein.core.quality import quality_gates as qg

        gate_fn = qg.run_pii_gate_sync if step.name == "pii_scan" else qg.run_dlp_gate_sync
        scan_result = await asyncio.to_thread(
            gate_fn,
            self._config,
            run_dir,
            changed_files if self._changed_files_resolved else None,
        )
        status: GateStatus = "pass" if scan_result.passed else "fail"
        return GateResult(
            name=step.name,
            status=status,
            required=step.required,
            blocked=step.required and not scan_result.passed and scan_result.blocked,
            cached=False,
            duration_ms=0,
            details=scan_result.detail,
            metadata={},
        )

    async def _execute_mutation_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
        _changed_files: list[str],
    ) -> GateResult:
        from bernstein.core.quality import quality_gates as qg

        if step.name == "agent_test_mutation":
            ok, detail, score, evidence_status = await asyncio.to_thread(
                qg.run_agent_test_mutation_gate_sync,
                self._config,
                task,
                run_dir,
            )
        else:
            ok, detail, score, evidence_status = await asyncio.to_thread(
                qg.run_mutation_gate_sync, self._config, run_dir
            )

        # If evidence is missing (tool missing, subprocess died), return inconclusive.
        if evidence_status is not None:
            return GateResult(
                name=step.name,
                status="inconclusive",
                reason=evidence_status,
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=detail,
                metadata={"mutation_score": score} if score is not None else {},
            )

        return GateResult(
            name=step.name,
            status="pass" if ok else "fail",
            required=step.required,
            blocked=step.required and not ok,
            cached=False,
            duration_ms=0,
            details=detail,
            metadata={"mutation_score": score} if score is not None else {},
        )

    async def _execute_intent_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
        _changed_files: list[str],
    ) -> GateResult:
        from bernstein.core.quality import quality_gates as qg

        verdict, blocked = await asyncio.to_thread(
            qg.run_intent_gate_sync,
            task,
            run_dir,
            self._config.intent_verification,
        )
        return GateResult(
            name="intent_verification",
            status="fail" if blocked else "pass",
            required=step.required,
            blocked=step.required and blocked,
            cached=False,
            duration_ms=0,
            details=f"Intent verdict: {verdict.verdict} - {verdict.reason}",
            metadata={"verdict": verdict.verdict, "model": verdict.model},
        )

    async def _execute_dep_audit_gate(
        self,
        step: GatePipelineStep,
        _task: Task,
        run_dir: Path,
        _changed_files: list[str],
    ) -> GateResult:
        command = step.command_override or self._config.dep_audit_command
        return await self._run_command_gate(
            step,
            command,
            run_dir,
            self._config.timeout_s,
            pass_detail="no vulnerable dependencies found",
        )

    async def _execute_plugin_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        plugin = self._plugin_registry().get(step.name)
        if plugin is None:
            raise ValueError(f"Unsupported gate name: {step.name!r}")
        try:
            plugin_result = await asyncio.to_thread(plugin.run, changed_files, run_dir, task.title, task.description)
        except Exception as exc:
            # The plugin died before producing a verdict. Issue #4181 says we
            # must not coerce an inability-to-evaluate into pass/fail — the
            # runner cannot honestly say "this gate passed", so return
            # ``inconclusive`` with the closed-set ``runner-died-before-output``
            # reason. ``blocked`` semantics stay aligned with ``fail`` at a
            # required gate (the verdict differs, the outcome does not).
            logger.warning("Gate plugin %r died before output: %s", step.name, exc)
            return GateResult(
                name=step.name,
                status="inconclusive",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Gate plugin {step.name!r} failed: {exc}",
                metadata={},
                reason="runner-died-before-output",
            )
        # ``inconclusive`` blocks at a required gate just like ``fail``; the
        # verdict differs, the promotion decision does not (issue #4181).
        blocked = plugin_result.blocked or (step.required and plugin_result.status in {"fail", "inconclusive"})
        return GateResult(
            name=step.name,
            status=plugin_result.status,
            required=step.required,
            blocked=blocked,
            cached=False,
            duration_ms=0,
            details=plugin_result.details,
            metadata=dict(plugin_result.metadata),
            reason=plugin_result.reason,
            scope=plugin_result.scope,
        )

    async def _execute_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        # Threaded sync gates (step, run_dir, changed_files)
        _sync_cf_gates: dict[str, Any] = {
            "auto_format": self._run_auto_format_gate_sync,
            "complexity_check": self._run_complexity_gate_sync,
            "dead_code": self._run_dead_code_gate_sync,
            "comment_quality": self._run_comment_quality_gate_sync,
            "import_cycle": self._run_import_cycle_gate_sync,
            "coverage_delta": self._run_coverage_delta_gate_sync,
            "merge_conflict": self._run_merge_conflict_gate_sync,
            "large_file": self._run_large_file_gate_sync,
            "run_config": self._run_run_config_gate_sync,
        }
        sync_fn = _sync_cf_gates.get(step.name)
        if sync_fn is not None:
            return await asyncio.to_thread(sync_fn, step, run_dir, changed_files)

        # Threaded sync gates (step, run_dir) - no changed_files
        _sync_no_cf_gates: dict[str, Any] = {
            "benchmark": self._run_benchmark_gate_sync,
            "migration_reversibility": self._run_migration_reversibility_gate_sync,
        }
        sync_no_cf = _sync_no_cf_gates.get(step.name)
        if sync_no_cf is not None:
            return await asyncio.to_thread(sync_no_cf, step, run_dir)

        # Async gates with custom dispatch
        _async_gates: dict[str, Any] = {
            "test_expansion": lambda s, t, rd, cf: asyncio.to_thread(self._run_test_expansion_gate_sync, s, t, rd, cf),
            "lint": self._execute_lint_gate,
            "type_check": self._execute_type_check_gate,
            "tests": self._run_tests_gate,
            "security_scan": self._execute_security_scan_gate,
            "pii_scan": self._execute_scan_gate,
            "dlp_scan": self._execute_scan_gate,
            "mutation_testing": self._execute_mutation_gate,
            "agent_test_mutation": self._execute_mutation_gate,
            "intent_verification": self._execute_intent_gate,
            "dep_audit": self._execute_dep_audit_gate,
            "integration_test_gen": lambda s, t, rd, _cf: self._run_integration_test_gen_gate(s, t, rd),
            "review_rubric": lambda s, t, rd, _cf: self._run_review_rubric_gate(s, t, rd),
            "behavior_probe": lambda s, _t, rd, cf: self._run_behavior_probe_gate(s, rd, cf),
            "fix_proof": lambda s, t, rd, cf: self._run_fix_proof_gate(s, t, rd, cf),
        }
        async_fn = _async_gates.get(step.name)
        if async_fn is not None:
            return await async_fn(step, task, run_dir, changed_files)

        return await self._execute_plugin_gate(step, task, run_dir, changed_files)

    async def _run_command_gate(
        self,
        step: GatePipelineStep,
        command: str,
        run_dir: Path,
        timeout_s: int,
        *,
        pass_detail: str | None = None,
    ) -> GateResult:
        from bernstein.core.quality import quality_gates as qg

        result = await asyncio.to_thread(qg.run_command_sync, command, run_dir, timeout_s)
        ok, detail, exit_code = result
        status: GateStatus
        blocked = False
        normalized_detail = detail
        if detail.startswith(_TIMED_OUT_PREFIX):
            status = "timeout"
            blocked = step.required
        elif ok:
            status = "pass"
            normalized_detail = pass_detail or detail
        elif _command_is_missing(exit_code, detail):
            status = "command_not_found"
            blocked = step.required
            normalized_detail = f"Command not found: {detail}"
        else:
            status = "fail"
            blocked = step.required
        return GateResult(
            name=step.name,
            status=status,
            required=step.required,
            blocked=blocked,
            cached=False,
            duration_ms=0,
            details=normalized_detail,
            metadata={"command": command},
        )

    async def _run_tests_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run the tests gate, optionally recording flaky-test telemetry."""
        from bernstein.core.quality import quality_gates as qg
        from bernstein.core.quality.flaky_detector import FlakyDetector, parse_pytest_output

        command = self._tests_command(step, run_dir, changed_files)
        if command is None:
            return self._skipped(step, "No impacted tests detected.")

        ok, detail, _exit_code = await asyncio.to_thread(qg.run_command_sync, command, run_dir, self._config.timeout_s)
        metadata: dict[str, Any] = {"command": command}
        if detail.startswith(_TIMED_OUT_PREFIX):
            return GateResult(
                name=step.name,
                status="timeout",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=detail,
                metadata=metadata,
            )

        status: GateStatus = "pass" if ok else "fail"
        blocked = step.required and not ok
        details = "all tests passing" if ok else detail

        if self._config.flaky_detection:
            detector = FlakyDetector(
                self._workdir,
                min_runs=self._config.flaky_min_runs,
                flaky_threshold=self._config.flaky_threshold,
            )
            runs = parse_pytest_output(detail, run_id=task.id)
            if runs:
                await asyncio.to_thread(detector.record_run, runs)
                flaky_result = await asyncio.to_thread(detector.analyze)
                if flaky_result.newly_detected:
                    metadata["new_flaky_tests"] = flaky_result.newly_detected
                    if ok:
                        status = "warn"
                        blocked = False
                        details = (
                            f"all tests passing; newly detected flaky tests: {', '.join(flaky_result.newly_detected)}"
                        )

        return GateResult(
            name=step.name,
            status=status,
            required=step.required,
            blocked=blocked,
            cached=False,
            duration_ms=0,
            details=details,
            metadata=metadata,
        )

    def _run_complexity_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run the complexity delta gate."""
        python_files = self._python_files(changed_files)
        command = self._complexity_gate_command(step, python_files)
        if command is None:
            return self._skipped(step, _NO_PYTHON_FILES)

        current_score, detail = self._measure_complexity_sync(command, run_dir)
        if current_score is None:
            return self._command_failure_result(step, detail, command)

        baseline_score, baseline_detail = self._measure_complexity_base_sync(command)
        if baseline_score is None:
            return GateResult(
                name=step.name,
                status="inconclusive",
                reason="evidence-missing",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Complexity average: {current_score:.2f}; baseline unavailable ({baseline_detail})",
                metadata={"command": command, "average_complexity": current_score},
            )

        delta_ratio = 0.0 if baseline_score == 0 else (current_score - baseline_score) / baseline_score
        passed = delta_ratio <= self._config.complexity_threshold
        detail_text = (
            f"Complexity average: {baseline_score:.2f} -> {current_score:.2f} "
            f"(delta {delta_ratio:+.1%}, threshold {self._config.complexity_threshold:.1%})"
        )
        return GateResult(
            name=step.name,
            status="pass" if passed else "fail",
            required=step.required,
            blocked=step.required and not passed,
            cached=False,
            duration_ms=0,
            details=detail_text,
            metadata={"command": command, "average_complexity": current_score, "baseline_complexity": baseline_score},
        )

    def _run_dead_code_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run the dead-code gate.

        Runs vulture (or a custom command) on changed Python files, then
        augments with AST-based cross-codebase caller analysis via
        :mod:`bernstein.core.dead_code_detector`.
        """
        from bernstein.core import dead_code_detector  # type: ignore[attr-defined]  # meta-path redirect
        from bernstein.core.quality import quality_gates as qg

        python_files = self._python_files(changed_files)
        if not python_files:
            return self._skipped(step, _NO_PYTHON_FILES)

        command = self._dead_code_command(step, python_files)
        ok, vulture_detail, exit_code = qg.run_command_sync(command, run_dir, self._config.timeout_s)
        # A gate whose tool is absent has no verdict to give. vulture is not a project dependency,
        # so this is the state of a fresh checkout rather than an edge case -- and reporting it as
        # `fail` told an operator their code had dead code in it, and told anything counting gate
        # failures as findings that an uninstalled tool was a catch (#5869).
        if _command_is_missing(exit_code, vulture_detail):
            return GateResult(
                name=step.name,
                status="command_not_found",
                required=step.required,
                # Still blocks a REQUIRED gate: a gate that could not run has not cleared anything.
                # What changes is that the reason now names the tool instead of the code.
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Command not found: {command} -- {vulture_detail}".rstrip(" -"),
                metadata={"command": command},
            )
        if vulture_detail.startswith(_TIMED_OUT_PREFIX):
            return GateResult(
                name=step.name,
                status="timeout",
                required=step.required,
                blocked=False,
                cached=False,
                duration_ms=0,
                details=vulture_detail,
                metadata={"command": command},
            )

        try:
            report = dead_code_detector.analyse(
                python_files,
                run_dir,
                check_unused_imports=self._config.dead_code_check_unused_imports,
                check_unreachable=self._config.dead_code_check_unreachable,
                check_lost_callers=self._config.dead_code_check_lost_callers,
            )
        except Exception as exc:  # pragma: no cover
            logger.warning("dead_code_detector.analyse failed: %s", exc)
            report = dead_code_detector.DeadCodeReport()

        return GateRunnerCommandsMixin._build_dead_code_result(step, command, ok, vulture_detail, report)

    def _run_comment_quality_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run the comment-quality gate on changed Python files.

        Checks docstring accuracy, completeness, redundancy, and style via
        :mod:`bernstein.core.comment_quality`.
        """
        from bernstein.core import comment_quality  # type: ignore[attr-defined]  # meta-path redirect

        python_files = self._python_files(changed_files)
        if not python_files:
            return self._skipped(step, _NO_PYTHON_FILES)

        raw_style = self._config.comment_quality_docstyle
        valid_styles = ("google", "numpy", "rest", "auto")
        docstyle: DocstyleKind = raw_style if raw_style in valid_styles else "auto"  # type: ignore[assignment]

        try:
            report = comment_quality.analyse(
                python_files,
                run_dir,
                docstyle=docstyle,
            )
        except Exception as exc:  # pragma: no cover
            # ``comment_quality.analyse`` died before producing a verdict.
            # Issue #4181 says we must not coerce an inability-to-evaluate
            # into pass/fail — the evaluator could not look at the code,
            # so it cannot honestly say "pass", and "fail" trains operators
            # to re-run until green. Return ``inconclusive`` with the
            # closed-set ``runner-died-before-output`` reason; ``blocked``
            # stays aligned with ``fail`` at a required gate.
            logger.warning("comment_quality.analyse failed: %s", exc)
            return GateResult(
                name=step.name,
                status="inconclusive",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Comment quality gate error: {exc}",
                metadata={},
                reason="runner-died-before-output",
            )

        if report.passed and not report.issues:
            return GateResult(
                name=step.name,
                status="pass",
                required=step.required,
                blocked=False,
                cached=False,
                duration_ms=0,
                details=report.summary(),
                metadata={
                    "checked_functions": report.checked_functions,
                    "issue_count": 0,
                },
            )

        issue_lines = "\n".join(f"  [{i.kind}] {i.file}:{i.line} {i.symbol}: {i.detail}" for i in report.issues)
        status: GateStatus = "fail" if not report.passed else "warn"
        return GateResult(
            name=step.name,
            status=status,
            required=step.required,
            blocked=step.required and not report.passed,
            cached=False,
            duration_ms=0,
            details=f"{report.summary()}\n{issue_lines}",
            metadata={
                "checked_functions": report.checked_functions,
                "issue_count": len(report.issues),
                "blocking_issues": sum(1 for i in report.issues if i.kind in ("inaccurate", "incomplete")),
            },
        )

    def _run_import_cycle_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run the import-cycle gate with a built-in AST fallback."""
        command = self._optional_command("import_cycle", step.command_override)
        python_files = self._python_files(changed_files)
        if not python_files:
            return self._skipped(step, _NO_PYTHON_FILES)
        if command is not None:
            result = self._run_command_and_capture(command, run_dir)
            ok, detail, exit_code = result
            if ok:
                return GateResult(
                    name=step.name,
                    status="pass",
                    required=step.required,
                    blocked=False,
                    cached=False,
                    duration_ms=0,
                    details="no import cycles detected",
                    metadata={"command": command},
                )
            if _command_is_missing(exit_code, detail):
                return GateResult(
                    name=step.name,
                    status="command_not_found",
                    required=step.required,
                    blocked=step.required,
                    cached=False,
                    duration_ms=0,
                    details=f"Command not found: {detail}",
                    metadata={"command": command},
                )
            return self._command_failure_result(step, detail, command)

        has_cycles, detail = self._detect_import_cycles_builtin(python_files, run_dir)
        return GateResult(
            name=step.name,
            status="fail" if has_cycles else "pass",
            required=step.required,
            blocked=step.required and has_cycles,
            cached=False,
            duration_ms=0,
            details=detail,
            metadata={},
        )

    def _run_coverage_delta_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run the coverage-delta gate."""
        from bernstein.core.quality.coverage_gate import CoverageGate

        python_files = self._python_files(changed_files)
        if not python_files:
            return self._skipped(step, _NO_PYTHON_FILES)

        command = self._optional_command("coverage_delta", step.command_override)
        if command is not None:
            result = self._run_command_and_capture(command, run_dir)
            ok, detail, exit_code = result
            if ok:
                return GateResult(
                    name=step.name,
                    status="pass",
                    required=step.required,
                    blocked=False,
                    cached=False,
                    duration_ms=0,
                    details=detail,
                    metadata={"command": command},
                )
            if _command_is_missing(exit_code, detail):
                return GateResult(
                    name=step.name,
                    status="command_not_found",
                    required=step.required,
                    blocked=step.required,
                    cached=False,
                    duration_ms=0,
                    details=f"Command not found: {detail}",
                    metadata={"command": command},
                )
            return self._command_failure_result(step, detail, command)

        try:
            evaluation = CoverageGate(self._workdir, run_dir, base_ref=self._base_ref).evaluate()
        except Exception as exc:
            # The CoverageGate constructor / evaluate chain died before
            # producing a verdict. Issue #4181 says we must not coerce an
            # inability-to-evaluate into pass/fail — without an evaluation
            # we cannot honestly say "pass", and "fail" trains operators
            # to re-run until green. ``inconclusive`` with the closed-set
            # ``runner-died-before-output`` reason is the honest verdict;
            # ``blocked`` stays aligned with ``fail`` at a required gate.
            logger.warning("CoverageGate.evaluate failed: %s", exc)
            return GateResult(
                name=step.name,
                status="inconclusive",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Coverage gate evaluator failed: {exc}",
                metadata={},
                reason="runner-died-before-output",
            )
        return GateResult(
            name=step.name,
            status="pass" if evaluation.passed else "fail",
            required=step.required,
            blocked=step.required and not evaluation.passed,
            cached=False,
            duration_ms=0,
            details=evaluation.detail,
            metadata={
                "baseline_pct": evaluation.baseline_pct,
                "current_pct": evaluation.current_pct,
                "delta_pct": evaluation.delta_pct,
            },
        )

    def _run_benchmark_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
    ) -> GateResult:
        """Run the benchmark regression gate."""
        from bernstein.core.quality.benchmark_gate import BenchmarkGate

        cfg = self._config.benchmark
        command = step.command_override or cfg.command
        try:
            evaluation = BenchmarkGate(
                self._workdir,
                run_dir,
                base_ref=self._base_ref,
                benchmark_command=command,
                threshold=cfg.threshold,
            ).evaluate()
        except Exception as exc:
            # The BenchmarkGate constructor / evaluate chain died before
            # producing a verdict. Issue #4181 says we must not coerce an
            # inability-to-evaluate into pass/fail — without an evaluation
            # we cannot honestly say "pass", and "fail" trains operators
            # to re-run until green. ``inconclusive`` with the closed-set
            # ``runner-died-before-output`` reason is the honest verdict;
            # ``blocked`` stays aligned with ``fail`` at a required gate.
            logger.warning("BenchmarkGate.evaluate failed: %s", exc)
            return GateResult(
                name=step.name,
                status="inconclusive",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Benchmark gate evaluator failed: {exc}",
                metadata={},
                reason="runner-died-before-output",
            )
        regression_names = [r.name for r in evaluation.regressions]
        return GateResult(
            name=step.name,
            status="pass" if evaluation.passed else "fail",
            required=step.required,
            blocked=step.required and not evaluation.passed,
            cached=False,
            duration_ms=0,
            details=evaluation.detail,
            metadata={
                "threshold": cfg.threshold,
                "regressions": regression_names,
                "benchmark_count": len(evaluation.current_metrics),
            },
        )

    def _run_migration_reversibility_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
    ) -> GateResult:
        """Check that every DB migration has a corresponding down/rollback path."""
        from bernstein.core.quality.gate_commands import GateRunnerCommandsMixin

        alembic_count, alembic_issues = GateRunnerCommandsMixin._check_alembic_migrations(run_dir)
        sql_count, sql_issues = GateRunnerCommandsMixin._check_sql_migrations(run_dir)
        migration_count = alembic_count + sql_count
        issues = alembic_issues + sql_issues

        if migration_count == 0:
            return self._skipped(step, "No migration files found - skipping reversibility check.")

        if not issues:
            return GateResult(
                name=step.name,
                status="pass",
                required=step.required,
                blocked=False,
                cached=False,
                duration_ms=0,
                details=f"All {migration_count} migration(s) have rollback paths.",
                metadata={"migration_count": migration_count},
            )

        detail = f"{len(issues)} migration(s) missing rollback:\n" + "\n".join(f"  - {i}" for i in issues)
        return GateResult(
            name=step.name,
            status="fail",
            required=step.required,
            blocked=step.required,
            cached=False,
            duration_ms=0,
            details=detail,
            metadata={"migration_count": migration_count, "missing_rollback": len(issues)},
        )

    def _run_run_config_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Block a change that carries one of the run's own configuration files.

        A run resolves its overrides from an untracked overlay, so a
        configuration path inside a change is never the work that was asked
        for - it is the run's own state about to be proposed as a rewrite of
        the repository's configuration for every user of it. The check is a
        set membership test over the names git already reported, so it costs
        nothing to run on every task.

        ``run_dir`` is unused: the verdict depends only on which paths the
        change touches, never on their contents.
        """
        del run_dir
        verdict = check_paths(changed_files)
        if verdict.ok:
            return GateResult(
                name=step.name,
                status="pass",
                required=step.required,
                blocked=False,
                cached=False,
                duration_ms=0,
                details=verdict.details,
                metadata={"run_config_files": 0},
            )
        return GateResult(
            name=step.name,
            status="fail",
            required=step.required,
            blocked=step.required,
            cached=False,
            duration_ms=0,
            details=verdict.details,
            metadata={
                "run_config_files": len(verdict.offending_paths),
                "paths": list(verdict.offending_paths),
            },
        )

    def _run_large_file_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Warn when an agent-created or modified file exceeds 500 lines.

        Large files are a heuristic signal that a module should be decomposed.
        The gate always runs as a warning (never blocks) by default.
        """
        threshold = self._config.large_file_threshold
        oversized: list[tuple[str, int]] = []

        for rel_path in changed_files:
            file_path = run_dir / rel_path
            if not file_path.is_file():
                continue
            try:
                line_count = sum(1 for _ in file_path.open(encoding="utf-8", errors="ignore"))
            except OSError:
                continue
            if line_count > threshold:
                oversized.append((rel_path, line_count))

        if not oversized:
            return GateResult(
                name=step.name,
                status="pass",
                required=step.required,
                blocked=False,
                cached=False,
                duration_ms=0,
                details=f"No files exceed the {threshold}-line threshold.",
                metadata={"threshold": threshold},
            )

        lines = [f"  {path}: {count} lines (>{threshold})" for path, count in sorted(oversized)]
        detail = f"{len(oversized)} file(s) exceed {threshold} lines and should be decomposed:\n" + "\n".join(lines)
        # Always warn; never block - this is a heuristic, not a hard requirement.
        return GateResult(
            name=step.name,
            status="warn",
            required=step.required,
            blocked=False,
            cached=False,
            duration_ms=0,
            details=detail,
            metadata={"threshold": threshold, "oversized_files": len(oversized)},
        )

    def _run_auto_format_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Auto-format changed files in place before lint runs.

        Delegates to :func:`~bernstein.core.quality.auto_formatter.auto_format_changed_files`
        which supports Python (ruff), JS/TS (prettier), Rust (rustfmt), and
        Go (gofmt) via a pluggable registry.  Custom per-language commands from
        the gate config are injected as overrides.

        The gate always passes - it fixes rather than blocks.  Any files
        reformatted are reported in the gate details so that the commit/push
        step can stage the changes.
        """
        from bernstein.core.quality.auto_formatter import auto_format_changed_files
        from bernstein.core.quality.gate_commands import _build_registry_from_config

        if not changed_files:
            return self._skipped(step, "No changed files to format.")

        registry = _build_registry_from_config(self._config)

        results = auto_format_changed_files(
            workdir=run_dir,
            changed_files=changed_files,
            registry=registry,
        )

        if not results:
            return self._skipped(step, "No formattable files changed.")

        formatted: list[str] = []
        skipped_langs: list[str] = []
        total_duration_ms = 0

        for r in results:
            total_duration_ms += int(r.duration_s * 1000)
            if r.error:
                skipped_langs.append(f"{r.formatter_used} ({r.error})")
            elif r.files_formatted > 0:
                formatted.append(f"{r.formatter_used}: {r.files_formatted} file(s) reformatted")

        parts: list[str] = []
        if formatted:
            parts.append("; ".join(formatted))
        else:
            parts.append("all changed files already well-formatted")
        if skipped_langs:
            parts.append(f"skipped: {', '.join(skipped_langs)}")

        return GateResult(
            name=step.name,
            status="pass",
            required=step.required,
            blocked=False,
            cached=False,
            duration_ms=total_duration_ms,
            details=". ".join(parts),
            metadata={"formatted_langs": [r.split(":")[0] for r in formatted]},
        )

    async def _run_behavior_probe_gate(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run the behaviour-probe gate and attach its receipt to the result.

        The receipt (probe-set hash, per-probe outcomes, the minimal failing
        input) rides on ``metadata`` so a later reader can answer "what was
        this diff probed with" without re-deriving the plan.
        """
        from bernstein.core.quality.behavior_probe import (
            config_from_quality_gates,
            probe_changed_surface,
        )

        probe_config = config_from_quality_gates(self._config)
        try:
            result = await probe_changed_surface(run_dir, changed_files, probe_config)
        except Exception as exc:
            # The probe runner died before producing a verdict. Neither "pass"
            # (a bypass) nor "fail" (a lie) is honest here - issue #4181.
            logger.warning("behavior_probe gate failed: %s", exc)
            return GateResult(
                name=step.name,
                status="inconclusive",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Behaviour probe gate failed: {exc}",
                metadata={},
                reason="runner-died-before-output",
            )
        status: GateStatus = "pass" if result.passed else ("inconclusive" if result.reason else "fail")
        blocked = step.required and status in {"fail", "inconclusive"}
        return GateResult(
            name=step.name,
            status=status,
            required=step.required,
            blocked=blocked,
            cached=False,
            duration_ms=0,
            details=result.detail,
            metadata={"probe_receipt": result.receipt.to_dict()},
            reason=result.reason,
        )

    async def _run_integration_test_gen_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
    ) -> GateResult:
        """Run the integration test generation gate."""
        from bernstein.core.quality.integration_test_gen import IntegTestGenConfig, generate_and_run

        cfg = IntegTestGenConfig(
            enabled=True,
            block_on_fail=step.required,
        )
        try:
            result = await generate_and_run(task, run_dir, cfg)
        except Exception as exc:
            # The integration-test generator died before producing a verdict.
            # Issue #4181 says we must not coerce an inability-to-evaluate
            # into pass/fail — the generator could not even run, so neither
            # "pass" nor "fail" is honest. ``inconclusive`` with the
            # closed-set ``runner-died-before-output`` reason is the honest
            # verdict; ``blocked`` stays aligned with ``fail`` at a required
            # gate (the verdict differs, the outcome does not).
            logger.warning("integration_test_gen gate failed: %s", exc)
            return GateResult(
                name=step.name,
                status="inconclusive",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Integration test generation gate failed: {exc}",
                metadata={},
                reason="runner-died-before-output",
            )
        metadata: dict[str, Any] = {}
        if result.test_path:
            metadata["test_path"] = result.test_path
        if result.errors:
            metadata["errors"] = result.errors[:3]
        return GateResult(
            name=step.name,
            status="pass" if result.passed else "fail",
            required=step.required,
            blocked=result.blocked,
            cached=False,
            duration_ms=0,
            details=result.detail,
            metadata=metadata,
        )

    async def _run_fix_proof_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
        _changed_files: list[str],
    ) -> GateResult:
        from bernstein.core.quality.fix_proof import is_bug_fix_task, is_fix_proof_enabled, run_fix_proof

        if not is_bug_fix_task(task):
            return self._skipped(step, "Task is not a bug-fix task.")
        if self._config.pipeline is None and not is_fix_proof_enabled(self._config, task):
            return self._skipped(step, "fix_proof is disabled for this role/plan.")
        if task.metadata.get("fix_proof") is False:
            return self._skipped(step, "fix_proof explicitly disabled by task metadata.")

        proof_cmd = step.command_override or self._config.fix_proof_command
        try:
            receipt = await asyncio.to_thread(
                run_fix_proof,
                task=task,
                workdir=self._workdir,
                run_dir=run_dir,
                base_ref=self._base_ref,
                repeats=self._config.fix_proof_repeats,
                timeout_s=self._config.fix_proof_timeout_s,
                proof_command=proof_cmd,
                regression_command=self._config.fix_proof_regression_command,
                regression_paths=self._config.fix_proof_regression_paths,
                flaky_min_runs=self._config.flaky_min_runs,
                flaky_threshold=self._config.flaky_threshold,
            )
        except Exception as exc:
            logger.warning("fix_proof gate failed unexpectedly: %s", exc)
            return GateResult(
                name=step.name,
                status="inconclusive",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"fix_proof execution error: {exc}",
                metadata={},
                reason="runner-died-before-output",
            )

        status: GateStatus = receipt.verdict
        reason_code: str | None = None
        if status == "inconclusive":
            candidate = receipt.inconclusive_code or "evidence-missing"
            reason_code = candidate if candidate in INCONCLUSIVE_REASONS else "evidence-missing"
        blocked = step.required and status in {"fail", "inconclusive"}
        metadata: dict[str, Any] = {
            "fix_proof_receipt": receipt.to_dict(),
            "receipt_hash": receipt.receipt_hash,
            "lineage_entry_hash": receipt.lineage_entry_hash,
            "trees": dict(receipt.trees),
            "base_tree_id": receipt.base_tree_id,
            "proof_node_ids": list(receipt.proof_node_ids),
            "regression_node_ids": list(receipt.regression_node_ids),
            "proof_failure_ids": list(receipt.proof_failure_ids),
            "regression_ids": list(receipt.regression_ids),
            "verdict": receipt.verdict,
        }
        scope = VerificationScope(
            oracle_id="fix_proof",
            kind="fix_proof",
            checked=receipt.proof_node_ids + receipt.regression_node_ids,
            cannot_check=(),
        )
        return GateResult(
            name=step.name,
            status=status,
            required=step.required,
            blocked=blocked,
            cached=False,
            duration_ms=0,
            details=receipt.reason,
            metadata=metadata,
            reason=reason_code,
            scope=scope,
        )

    async def _run_review_rubric_gate(
        self,
        step: GatePipelineStep,
        task: Task,
        run_dir: Path,
    ) -> GateResult:
        """Run the multi-dimensional code review rubric gate."""
        from bernstein.core.quality.review_rubric import ReviewRubricConfig, RubricHistoryWriter, score_diff

        cfg = ReviewRubricConfig(
            enabled=True,
            block_below_threshold=step.required,
        )
        result = await score_diff(task, run_dir, cfg)
        RubricHistoryWriter(run_dir).record(task.id, result)
        metadata: dict[str, Any] = {"composite": result.composite}
        for dim in result.dimensions:
            metadata[dim.name] = dim.score
        if result.errors:
            metadata["errors"] = result.errors[:3]
        gate_status: Literal["pass", "warn", "fail"]
        if result.passed:
            gate_status = "pass"
        elif not step.required:
            gate_status = "warn"
        else:
            gate_status = "fail"
        return GateResult(
            name=step.name,
            status=gate_status,
            required=step.required,
            blocked=result.blocked,
            cached=False,
            duration_ms=0,
            details=result.detail,
            metadata=metadata,
        )

    def _run_merge_conflict_gate_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Run the merge-conflict prediction gate."""
        from bernstein.core.git_basic import is_git_repo, run_git
        from bernstein.core.merge_queue import detect_merge_conflicts

        if not changed_files:
            return self._skipped(step, "No changed files detected.")
        if not is_git_repo(run_dir):
            return self._skipped(step, "Not a git repository.")

        branch_result = run_git(["rev-parse", "--abbrev-ref", "HEAD"], run_dir)
        if not branch_result.ok:
            return GateResult(
                name=step.name,
                status="fail",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=branch_result.stderr.strip() or "Failed to resolve current branch",
                metadata={},
            )
        branch = branch_result.stdout.strip()
        if not branch or branch == "HEAD":
            return self._skipped(step, "Detached HEAD; merge conflict prediction skipped.")

        result = detect_merge_conflicts(branch, self._base_ref, run_dir)
        if result.has_conflicts:
            return GateResult(
                name=step.name,
                status="fail",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=f"Conflicts predicted in: {', '.join(result.conflicting_files)}",
                metadata={"branch": branch, "base_ref": self._base_ref},
            )
        return GateResult(
            name=step.name,
            status="pass",
            required=step.required,
            blocked=False,
            cached=False,
            duration_ms=0,
            details="No merge conflicts predicted.",
            metadata={"branch": branch, "base_ref": self._base_ref},
        )

    def _run_command_and_capture(self, command: str, run_dir: Path) -> tuple[bool, str, int]:
        """Execute a command gate synchronously and capture its output."""
        from bernstein.core.quality import quality_gates as qg

        return qg.run_command_sync(command, run_dir, self._config.timeout_s)

    def _command_failure_result(self, step: GatePipelineStep, detail: str, command: str) -> GateResult:
        """Translate a command failure into a gate result."""
        if detail.startswith(_TIMED_OUT_PREFIX):
            return GateResult(
                name=step.name,
                status="timeout",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=detail,
                metadata={"command": command},
            )
        if detail.startswith(_COMMAND_ERROR_PREFIX):
            # The command could not be executed at all (OSError from
            # subprocess.run: shell unavailable, cwd vanished, ...). No
            # evidence was produced, so neither "pass" (a bypass) nor
            # "fail" (a lie that trains operators to re-run until green)
            # is honest — issue #4181. ``evidence-missing`` is the closed
            # reason; at a required gate this blocks exactly like ``fail``.
            return GateResult(
                name=step.name,
                status="inconclusive",
                reason="evidence-missing",
                required=step.required,
                blocked=step.required,
                cached=False,
                duration_ms=0,
                details=detail,
                metadata={"command": command},
            )
        # Non-zero exit with captured output: the tool ran and reported a
        # real failure — that is evidence, and it is unfavourable. ``fail``
        # is the honest verdict here (distinct from the absent-evidence
        # cases above, which carry ``inconclusive``).
        return GateResult(
            name=step.name,
            status="fail",
            required=step.required,
            blocked=step.required,
            cached=False,
            duration_ms=0,
            details=detail,
            metadata={"command": command},
        )

    def _complexity_gate_command(self, step: GatePipelineStep, python_files: list[str]) -> str | None:
        """Build the complexity gate command for changed Python files."""
        if not python_files:
            return None
        command = step.command_override or self._config.complexity_check_command
        if not command:
            return None
        return f"{command} {self._quote_paths(python_files)}"

    def _dead_code_command(self, step: GatePipelineStep, python_files: list[str]) -> str:
        """Build the dead-code command line."""
        command = step.command_override or self._config.dead_code_command
        return f"{command} {self._quote_paths(python_files)} --min-confidence {self._config.dead_code_min_confidence}"

    def _measure_complexity_sync(self, command: str, cwd: Path) -> tuple[float | None, str]:
        """Execute a complexity command and parse its average score."""
        result = self._run_command_and_capture(command, cwd)
        ok, detail, exit_code = result
        if exit_code == 127:
            return None, f"Command not found: {detail}"
        if not ok:
            return None, detail
        score = self._parse_complexity_average(detail)
        if score is None:
            return None, "Could not parse complexity output."
        return score, detail

    def _measure_complexity_base_sync(self, command: str) -> tuple[float | None, str]:
        """Measure complexity against the configured base ref in a temporary worktree."""
        temp_parent = self._workdir / ".sdd" / "tmp"
        temp_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="complexity-base-", dir=temp_parent) as temp_dir:
            temp_path = Path(temp_dir)
            add_proc = subprocess.run(
                ["git", "worktree", "add", "--detach", str(temp_path), self._base_ref],
                cwd=self._workdir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if add_proc.returncode != 0:
                return None, add_proc.stderr.strip() or f"Failed to create baseline worktree for {self._base_ref}"
            try:
                return self._measure_complexity_sync(command, temp_path)
            finally:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(temp_path)],
                    cwd=self._workdir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                )

    @staticmethod
    def _extract_complexity_from_dict(raw_map: dict[str, object]) -> float | None:
        """Extract complexity average from a parsed JSON dict."""
        for key in ("average_complexity", "average", "mean_complexity"):
            value = raw_map.get(key)
            if isinstance(value, (int, float)):
                return float(value)
        complexities: list[float] = []
        for value in raw_map.values():
            if not isinstance(value, list):
                continue
            for item in cast("list[object]", value):
                if isinstance(item, dict):
                    complexity = cast("dict[str, object]", item).get("complexity")
                    if isinstance(complexity, (int, float)):
                        complexities.append(float(complexity))
        return sum(complexities) / len(complexities) if complexities else None

    def _parse_complexity_average(self, output: str) -> float | None:
        """Parse an average complexity score from command output."""
        try:
            raw: object = json.loads(output)
        except json.JSONDecodeError:
            raw = None
        if isinstance(raw, dict):
            result = self._extract_complexity_from_dict(cast("dict[str, object]", raw))
            if result is not None:
                return result
        try:
            return float(output.strip())
        except ValueError:
            return None

    @staticmethod
    def _discover_source_modules(run_dir: Path) -> tuple[dict[str, Path], Path]:
        """Discover Python source modules, returning module-to-path map and source root."""
        source_root = run_dir / "src"
        search_root = source_root if source_root.exists() else run_dir
        module_to_path: dict[str, Path] = {}
        for py_file in sorted(search_root.rglob("*.py")):
            rel_parts = py_file.relative_to(run_dir).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            if "tests" in rel_parts:
                continue
            module = _module_name_from_path(py_file, search_root)
            if module:
                module_to_path[module] = py_file
        return module_to_path, search_root

    @staticmethod
    def _build_import_graph(module_to_path: dict[str, Path]) -> dict[str, set[str]]:
        """Build a module import graph from AST parsing."""
        graph: dict[str, set[str]] = {mod: set() for mod in module_to_path}
        for module, path in module_to_path.items():
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name in module_to_path:
                            graph[module].add(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    target = _resolve_import_from(module, node.level, node.module)
                    if target and target in module_to_path:
                        graph[module].add(target)
        return graph

    @staticmethod
    def _find_cycles(
        graph: dict[str, set[str]],
        changed_modules: set[str],
    ) -> set[tuple[str, ...]]:
        """Find import cycles that intersect with changed modules via DFS."""
        cycles: set[tuple[str, ...]] = set()
        visited: set[str] = set()
        stack: list[str] = []
        in_stack: set[str] = set()

        def visit(node: str) -> None:
            visited.add(node)
            stack.append(node)
            in_stack.add(node)
            for neighbor in graph.get(node, set()):
                if neighbor not in visited:
                    visit(neighbor)
                elif neighbor in in_stack:
                    start = stack.index(neighbor)
                    cycle = (*stack[start:], neighbor)
                    if changed_modules.intersection(cycle):
                        cycles.add(cycle)
            stack.pop()
            in_stack.discard(node)

        for module in graph:
            if module not in visited:
                visit(module)
        return cycles

    def _detect_import_cycles_builtin(self, changed_files: list[str], run_dir: Path) -> tuple[bool, str]:
        """Detect import cycles with a simple AST-based resolver."""
        module_to_path, search_root = self._discover_source_modules(run_dir)
        graph = self._build_import_graph(module_to_path)

        changed_modules = {
            _module_name_from_path(run_dir / rel_path, search_root)
            for rel_path in changed_files
            if rel_path.endswith(".py")
        }
        changed_modules.discard("")

        cycles = self._find_cycles(graph, changed_modules)
        if not cycles:
            return False, "No import cycles detected."
        cycle_lines = [" -> ".join(cycle) for cycle in sorted(cycles)]
        return True, "Import cycles detected: " + "; ".join(cycle_lines)

    def _plugin_registry(self) -> GatePluginRegistry:
        """Return a cached quality-gate plugin registry."""
        from bernstein.core.quality.gate_plugins import GatePluginRegistry

        if self._gate_plugin_registry is None:
            registry = GatePluginRegistry(self._workdir, built_in_names=VALID_GATE_NAMES)
            registry.discover()
            self._gate_plugin_registry = registry
        return self._gate_plugin_registry

    def _resolve_pipeline(self) -> list[GatePipelineStep]:
        pipeline = self._config.pipeline if self._config.pipeline is not None else build_default_pipeline(self._config)
        normalized: list[GatePipelineStep] = []
        for step in pipeline:
            if step.name not in VALID_GATE_NAMES and self._plugin_registry().get(step.name) is None:
                raise ValueError(f"Unsupported gate name: {step.name!r}")
            normalized.append(
                GatePipelineStep(
                    name=step.name,
                    required=step.required,
                    condition=normalize_gate_condition(step.condition),
                    command_override=step.command_override,
                )
            )
        return normalized

    def _condition_matches(self, condition: str, changed_files: list[str]) -> bool:
        if not self._changed_files_resolved:
            return True
        if condition == "always":
            return True
        if condition == "any_changed":
            return bool(changed_files)
        if condition == "python_changed":
            return bool(self._python_files(changed_files))
        if condition == "tests_changed":
            return any(self._is_test_path(path) for path in changed_files)
        if condition == "deps_changed":
            return any(_is_dep_file(path) for path in changed_files)
        raise ValueError(f"Unsupported gate condition: {condition!r}")

    def _lint_command(self, step: GatePipelineStep, changed_files: list[str]) -> str | None:
        if step.command_override is not None:
            return step.command_override
        python_files = self._python_files(changed_files)
        if self._changed_files_resolved:
            if not python_files:
                return None
            # Preserve command prefix (e.g., "uv run") from configured lint_command
            lint_prefix = self._extract_command_prefix(self._config.lint_command, "ruff check")
            return f"{lint_prefix} {self._quote_paths(python_files)}"
        return self._config.lint_command

    def _type_check_command(self, step: GatePipelineStep, changed_files: list[str]) -> str | None:
        if step.command_override is not None:
            return step.command_override
        python_files = self._python_files(changed_files)
        if self._changed_files_resolved:
            if not python_files:
                return None
            expanded = self._expand_type_check_files(python_files)
            # Preserve command prefix (e.g., "uv run") from configured type_check_command
            type_check_prefix = self._extract_command_prefix(self._config.type_check_command, "pyright")
            return f"{type_check_prefix} {self._quote_paths(expanded)}"
        return self._config.type_check_command

    def _expand_type_check_files(self, python_files: list[str]) -> list[str]:
        """Expand changed Python files to include transitive importers.

        Uses the source dependency graph to find all modules that directly or
        transitively import the changed files.  This ensures that a signature
        change in one module triggers type-checking of all impacted callers.

        Falls back to the original changed-file list when the dependency index
        is unavailable or the graph is empty.

        Args:
            python_files: Relative paths of changed ``.py`` files.

        Returns:
            Sorted list of Python file paths covering changed files plus
            all discovered dependents.
        """
        from bernstein.core.quality.test_impact import TestImpactAnalyzer

        try:
            analyzer = TestImpactAnalyzer(self._workdir)
            expanded = analyzer.get_dependent_source_files(python_files)
            # Only keep .py files in the expanded set.
            return [f for f in expanded if f.endswith(".py")]
        except Exception:
            logger.debug("Dependency expansion for type-check failed; using changed files only", exc_info=True)
            return python_files

    def _tests_command(self, step: GatePipelineStep, run_dir: Path, changed_files: list[str]) -> str | None:
        from bernstein.core.quality.flaky_detector import FlakyDetector
        from bernstein.core.quality.test_impact import TestImpactAnalyzer

        command: str | None
        if step.command_override is not None:
            command = step.command_override
        elif not self._changed_files_resolved:
            command = self._config.test_command
        else:
            analyzer = TestImpactAnalyzer(run_dir)
            analysis = analyzer.analyze(changed_files)
            if analysis.fallback_used:
                command = self._config.test_command
            elif analysis.affected_tests:
                command = f"uv run pytest {self._quote_paths(analysis.affected_tests)} -x -q"
            else:
                command = self._config.test_command if self._python_files(changed_files) else None
        if command is None:
            return None
        if self._config.flaky_detection:
            deselect = FlakyDetector(
                self._workdir,
                min_runs=self._config.flaky_min_runs,
                flaky_threshold=self._config.flaky_threshold,
            ).pytest_deselect_args()
            if deselect:
                command = f"{command} {deselect}"
        return command

    def _optional_command(self, gate_name: str, command_override: str | None) -> str | None:
        if command_override is not None:
            return command_override
        return {
            "security_scan": self._config.security_scan_command,
            "coverage_delta": self._config.coverage_delta_command,
            "complexity_check": self._config.complexity_check_command,
            "import_cycle": self._config.import_cycle_command,
        }[gate_name]

    def _python_files(self, changed_files: list[str]) -> list[str]:
        return [path for path in changed_files if path.endswith(".py")]

    def _quote_paths(self, paths: list[str]) -> str:
        return shlex.join(paths)

    @staticmethod
    def _extract_command_prefix(configured_command: str, base_command: str) -> str:
        """Extract command prefix from a configured command, preserving tool runners like 'uv run'.

        Args:
            configured_command: The full configured command (e.g., "uv run ruff check .")
            base_command: The base tool command to find (e.g., "ruff check" or "pyright")

        Returns:
            The command prefix including any tool runners (e.g., "uv run ruff check")
        """
        # Find where the base command starts in the configured command
        idx = configured_command.find(base_command)
        if idx == -1:
            # Base command not found, return it as-is
            return base_command
        # Return everything up to and including the base command
        return configured_command[: idx + len(base_command)]

    @staticmethod
    def _find_tests_by_name(run_dir: Path, module_name: str) -> set[str]:
        """Find test files matching a module name by naming convention."""
        found: set[str] = set()
        for pattern in (f"tests/**/test_{module_name}.py", f"tests/**/*{module_name}*test.py"):
            for candidate in sorted(run_dir.glob(pattern)):
                if candidate.is_file():
                    found.add(candidate.relative_to(run_dir).as_posix())
        return found

    @staticmethod
    def _find_tests_in_ancestor_dirs(run_dir: Path, source_path: Path) -> set[str]:
        """Find test files in tests/ directories near a source file."""
        found: set[str] = set()
        parent = source_path.parent
        candidate_dirs = [
            parent / "tests",
            *(ancestor / "tests" for ancestor in parent.parents if ancestor != run_dir.parent),
        ]
        for candidate_dir in candidate_dirs:
            if not candidate_dir.exists() or not candidate_dir.is_dir():
                continue
            try:
                candidate_dir.relative_to(run_dir)
            except ValueError:
                continue
            for test_file in sorted(candidate_dir.glob("test_*.py")):
                if test_file.is_file():
                    found.add(test_file.relative_to(run_dir).as_posix())
        return found

    def _impacted_tests(self, run_dir: Path, changed_python_files: list[str]) -> list[str]:
        impacted: set[str] = set()
        for rel_path in changed_python_files:
            module_name = Path(rel_path).stem
            impacted.update(self._find_tests_by_name(run_dir, module_name))
            impacted.update(self._find_tests_in_ancestor_dirs(run_dir, run_dir / rel_path))
        return sorted(impacted)

    def _resolve_changed_files_sync(self, task: Task, run_dir: Path) -> list[str] | None:
        owned = self._existing_relative_paths(run_dir, task.owned_files)
        if owned:
            return owned
        git_diff = self._git_diff_changed_files(run_dir)
        if git_diff is not None:
            return git_diff
        return None

    def _existing_relative_paths(self, run_dir: Path, candidates: list[str]) -> list[str]:
        existing: list[str] = []
        for rel in candidates:
            candidate = run_dir / rel
            if candidate.exists() and candidate.is_file():
                existing.append(Path(rel).as_posix())
        return sorted(set(existing))

    def _git_diff_changed_files(self, run_dir: Path) -> list[str] | None:
        try:
            git_args, git_env = agent_git(["diff", "--name-only", f"{self._base_ref}..HEAD"], run_dir)
            proc = subprocess.run(
                ["git", *git_args],
                cwd=run_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                **git_env,
            )
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None
        if proc.returncode not in (0, 1):
            return None
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        return self._existing_relative_paths(run_dir, lines)

    def _hash_changed_files(self, run_dir: Path, changed_files: list[str]) -> list[dict[str, str]] | None:
        """Hash changed files for cache key. Returns None on read error."""
        hashed_files: list[dict[str, str]] = []
        for rel_path in sorted(changed_files):
            file_path = run_dir / rel_path
            if not file_path.exists() or not file_path.is_file():
                continue
            try:
                digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
            except OSError:
                return None
            hashed_files.append({"path": rel_path, "sha256": digest})
        return hashed_files

    def _build_gate_config_for_cache(self, step: GatePipelineStep) -> dict[str, object]:
        """Build the gate-specific config dict used for cache key hashing."""
        name = step.name
        cfg = self._config
        base: dict[str, object] = {
            "name": name,
            "required": step.required,
            "condition": step.condition,
            "command_override": step.command_override,
            "base_ref": self._base_ref,
            "timeout_s": cfg.timeout_s,
        }
        _gate_config_fields: dict[str, list[str]] = {
            "lint": ["lint_command"],
            "type_check": ["type_check_command"],
            "tests": ["test_command", "flaky_detection", "flaky_min_runs", "flaky_threshold"],
            "pii_scan": ["pii_scan_paths", "pii_ignore_paths", "pii_allowlist_prefixes"],
            "dlp_scan": [
                "dlp_scan",
                "dlp_check_license_violations",
                "dlp_check_regulated_data",
                "dlp_check_proprietary_data",
                "dlp_block_license_violations",
                "dlp_block_regulated_data",
                "dlp_block_proprietary_data",
                "dlp_internal_url_patterns",
                "dlp_ignore_paths",
                "dlp_allowlist_prefixes",
            ],
            "security_scan": ["security_scan", "security_scan_command"],
            "coverage_delta": ["coverage_delta", "coverage_delta_command"],
            "complexity_check": ["complexity_check", "complexity_threshold", "complexity_check_command"],
            "dead_code": [
                "dead_code_check",
                "dead_code_command",
                "dead_code_min_confidence",
                "dead_code_check_lost_callers",
                "dead_code_check_unused_imports",
                "dead_code_check_unreachable",
            ],
            "comment_quality": ["comment_quality_check", "comment_quality_docstyle"],
            "import_cycle": ["import_cycle_check", "import_cycle_command"],
            "merge_conflict": ["merge_conflict_check"],
        }
        for field_name in _gate_config_fields.get(name, []):
            base[field_name] = getattr(cfg, field_name, None)
        return base

    def _make_cache_key_sync(
        self,
        step: GatePipelineStep,
        run_dir: Path,
        changed_files: list[str],
    ) -> str | None:
        if step.name not in VALID_GATE_NAMES:
            return None
        if step.name in {"coverage_delta", "complexity_check", "merge_conflict", "test_expansion", "fix_proof"}:
            return None
        if step.name == "tests" and self._config.flaky_detection:
            return None
        if not self._config.cache_enabled or not self._changed_files_resolved:
            return None
        hashed_files = self._hash_changed_files(run_dir, changed_files)
        if hashed_files is None:
            return None
        relevant_config = self._build_gate_config_for_cache(step)
        payload = {"step": relevant_config, "files": hashed_files}
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def _get_cached_result_sync(self, cache_key: str) -> GateResult | None:
        self._ensure_cache_loaded_sync()
        raw = self._cache_entries.get(cache_key)
        if raw is None:
            return None
        status = raw.get("status")
        if status not in {"pass", "fail", "warn", "skipped"}:
            return None
        raw_scope = raw.get("scope")
        scope = None
        if raw_scope is not None:
            if not isinstance(raw_scope, dict):
                return None
            # Validate the wire shape before from_dict converts sequences:
            # tuple("path.py") would otherwise invent character coverage.
            for field_name in ("checked", "cannot_check"):
                values = raw_scope.get(field_name)
                if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                    return None
            for field_name in ("oracle_id", "kind"):
                value = raw_scope.get(field_name)
                if value is not None and not isinstance(value, str):
                    return None
            if not isinstance(raw_scope.get("evidence_ref", ""), str):
                return None
            try:
                scope = VerificationScope.from_dict(raw_scope)
            except (KeyError, TypeError, ValueError):
                return None
        return GateResult(
            name=str(raw["name"]),
            status=status,
            required=bool(raw["required"]),
            blocked=bool(raw["blocked"]),
            cached=False,
            duration_ms=int(raw["duration_ms"]),
            details=str(raw["details"]),
            metadata=dict(raw.get("metadata", {})),
            scope=scope,
        )

    def _store_cached_result_sync(self, cache_key: str, result: GateResult) -> None:
        self._ensure_cache_loaded_sync()
        with self._cache_lock:
            self._cache_entries[cache_key] = {
                "name": result.name,
                "status": result.status,
                "required": result.required,
                "blocked": result.blocked,
                "duration_ms": result.duration_ms,
                "details": result.details,
                "metadata": result.metadata,
                "scope": result.scope.to_dict() if result.scope is not None else None,
            }
            cache_path = self._workdir / ".sdd" / "caching" / "gate_cache.json"
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(self._cache_entries, indent=2, sort_keys=True), encoding="utf-8")

    def _ensure_cache_loaded_sync(self) -> None:
        if self._cache_loaded:
            return
        with self._cache_lock:
            if self._cache_loaded:
                return
            cache_path = self._workdir / ".sdd" / "caching" / "gate_cache.json"
            if cache_path.exists():
                try:
                    raw_data: object = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(raw_data, dict):
                        raw_entries = cast("dict[object, object]", raw_data)
                        entries: dict[str, dict[str, Any]] = {}
                        for key, value in raw_entries.items():
                            if isinstance(value, dict):
                                raw_value = cast("dict[object, Any]", value)
                                entries[str(key)] = {
                                    str(item_key): item_value for item_key, item_value in raw_value.items()
                                }
                        self._cache_entries = entries
                except (OSError, json.JSONDecodeError):
                    logger.warning("Failed to load gate cache from %s", cache_path)
            self._cache_loaded = True

    def _persist_report_sync(self, report: GateReport) -> None:
        report_dir = self._workdir / ".sdd" / "runtime" / "gates"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"{report.task_id}.json"
        report_path.write_text(json.dumps(asdict(report), indent=2, sort_keys=True), encoding="utf-8")

    def _skipped(self, step: GatePipelineStep, details: str) -> GateResult:
        return GateResult(
            name=step.name,
            status="skipped",
            required=step.required,
            blocked=False,
            cached=False,
            duration_ms=0,
            details=details,
            metadata={},
        )

    def _run_test_expansion_gate_sync(
        self,
        step: GatePipelineStep,
        task: Any,
        run_dir: Path,
        changed_files: list[str],
    ) -> GateResult:
        """Check module import reachability from tests in the same change.

        Static imports do not prove symbol calls, data flow, execution or dynamic imports.
        """
        source_files = [f for f in changed_files if not self._is_test_path(f) and f.endswith(".py")]
        if not source_files:
            return self._skipped(step, "No Python source files changed.")

        uncovered = find_uncovered_source_modules(run_dir, source_files, changed_files)
        coverage_file = run_dir / ".sdd" / "runtime" / "needs_coverage.json"
        if uncovered:
            coverage_file.parent.mkdir(parents=True, exist_ok=True)
            entries = [{"source_file": f, "expected_test": f"tests/unit/test_{Path(f).stem}.py"} for f in uncovered]
            coverage_file.write_text(json.dumps(entries, indent=2), encoding="utf-8")
        else:
            coverage_file.unlink(missing_ok=True)

        details = (
            f"{len(uncovered)} source module(s) not imported from changed tests: {', '.join(uncovered[:5])}"
            if uncovered
            else f"All {len(source_files)} source module(s) reachable from changed tests."
        )
        return GateResult(
            name=step.name,
            status="fail" if uncovered else "pass",
            required=step.required,
            blocked=bool(uncovered and step.required),
            cached=False,
            duration_ms=0,
            details=details,
            metadata={"uncovered_files": uncovered} if uncovered else {},
        )

    def _is_test_path(self, path: str) -> bool:
        candidate = Path(path)
        return (
            candidate.parts[:1] == ("tests",)
            or candidate.name.startswith("test_")
            or candidate.name.endswith("_test.py")
        )
