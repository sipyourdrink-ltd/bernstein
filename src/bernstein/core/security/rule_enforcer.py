"""Organizational rule enforcement: load .bernstein/rules.yaml, check violations.

Runs after quality gates, before approval gate. Hard-blocks merge on ``error``
severity violations; soft-flags ``warning`` severity violations.
Records results to .sdd/metrics/rule_violations.jsonl for trend analysis.

Rules file location: <workdir>/.bernstein/rules.yaml
If the file does not exist, rule enforcement is silently skipped. A mistake in
the file blocks every merge until it is corrected: a rule that cannot be
enforced as written is never treated as a rule that passed.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from bernstein.core.diff_paths import diff_lines
from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.git.git_basic import FULL_TEXT, commit_exists, decode_diff

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.models import Task

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config dataclasses
# ---------------------------------------------------------------------------


# Shared cast-type constants to avoid string duplication (Sonar S1192).
type _CAST_STR_NONE = str | None

#: Every rule type, with the field it cannot work without.
_REQUIRED_FIELD = {"forbidden_pattern": "pattern", "required_file": "path", "command": "command"}
_SEVERITIES = ("error", "warning")
_TEXT_FIELDS = ("pattern", "files", "path", "command", "message")
#: Top-level keys of rules.yaml. The last two belong to the permission-rule and
#: always-allow loaders, which may share the file.
_TOP_LEVEL_KEYS = ("version", "enabled", "rules", "permission_rules", "always_allow")


@dataclass(frozen=True)
class RuleSpec:
    """A single organizational rule loaded from .bernstein/rules.yaml.

    Attributes:
        id: Unique rule identifier (e.g. ``no-print-statements``).
        type: Rule type: ``forbidden_pattern`` | ``required_file`` | ``command``.
        description: Human-readable description of what is checked.
        severity: ``error`` = hard block, ``warning`` = soft flag.
        pattern: Regex pattern for ``forbidden_pattern`` type (diff additions).
        files: Glob pattern restricting which files to check (``None`` = all).
        exclude: Glob patterns for files to skip.
        path: File path for ``required_file`` type (relative to workdir).
        command: Shell command for ``command`` type; exit 0 = pass.
        message: Custom actionable message shown on violation.
    """

    id: str
    type: str  # "forbidden_pattern" | "required_file" | "command"
    description: str = ""
    severity: str = "error"  # "error" | "warning"
    pattern: str | None = None
    files: str | None = None
    exclude: list[str] = field(default_factory=list[str])
    path: str | None = None
    command: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class RulesConfig:
    """Parsed organizational rules configuration.

    Attributes:
        version: Config format version (currently 1).
        rules: Ordered list of rule specs to enforce.
        enabled: Master switch - when False, no rules run.
        problems: What in the file cannot be enforced as written, one line per
            mistake. Each one blocks the merge.
    """

    version: int = 1
    rules: list[RuleSpec] = field(default_factory=list[RuleSpec])
    enabled: bool = True
    problems: list[str] = field(default_factory=list[str])


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class RuleViolation:
    """A single rule violation found during enforcement.

    Attributes:
        rule_id: ID of the violated rule.
        description: What the rule checks (from RuleSpec.description).
        blocked: True if this is a hard block (``error`` severity).
        detail: Detailed explanation with file and line context.
        files: Files where the violation occurred.
        fix_hint: Actionable message telling the agent how to fix the issue.
    """

    rule_id: str
    description: str
    blocked: bool
    detail: str
    files: list[str] = field(default_factory=list[str])
    fix_hint: str = ""


@dataclass
class RuleEnforcerResult:
    """Overall result of all organizational rule checks for a task.

    Attributes:
        task_id: ID of the task checked.
        passed: True when no blocking (``error``) violations were found.
        violations: All violations found (both ``error`` and ``warning``).
    """

    task_id: str
    passed: bool
    violations: list[RuleViolation] = field(default_factory=list[RuleViolation])


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------


def _entry_problem(entry: dict[str, Any]) -> str | None:
    """Say why a rule entry cannot be enforced as written, or ``None`` when it can."""
    rule_type = entry.get("type", "forbidden_pattern")
    if rule_type not in tuple(_REQUIRED_FIELD):
        return f"unknown type {rule_type!r}, use one of: {', '.join(_REQUIRED_FIELD)}"
    severity = entry.get("severity", "error")
    if severity not in _SEVERITIES:
        return f"unknown severity {severity!r}, use one of: {', '.join(_SEVERITIES)}"
    for name in _TEXT_FIELDS:
        if not isinstance(entry.get(name), str | None):
            return f"{name!r} must be text, got {entry[name]!r}"
    if not entry.get(_REQUIRED_FIELD[rule_type]):
        return f"type {rule_type!r} needs {_REQUIRED_FIELD[rule_type]!r}"
    exclude: object = entry.get("exclude") or []
    if not isinstance(exclude, list) or not all(isinstance(glob, str) for glob in cast("list[object]", exclude)):
        return f"'exclude' must be a list of globs, got {exclude!r}"
    if rule_type == "forbidden_pattern":
        try:
            re.compile(entry["pattern"])
        except (re.error, OverflowError) as exc:
            return f"'pattern' is not a valid regex ({exc}): {entry['pattern']}"
    return None


def _is_always_allow_list(raw: object) -> bool:
    """Tell whether the file is a bare list of always-allow entries, which their loader accepts."""
    return isinstance(raw, list) and all(
        isinstance(entry, dict) and "tool" in entry for entry in cast("list[object]", raw)
    )


def load_rules_config(workdir: Path) -> RulesConfig | None:
    """Load ``.bernstein/rules.yaml`` from *workdir*.

    Returns ``None`` if there is nothing to enforce because the file does not
    exist or is empty. Whatever in the file cannot be enforced as written is
    listed in :attr:`RulesConfig.problems` instead of being skipped.

    Args:
        workdir: Project root directory.

    Returns:
        Parsed :class:`RulesConfig`, or ``None`` if absent/empty.
    """
    rules_path = workdir / ".bernstein" / "rules.yaml"
    if not rules_path.exists():
        return None

    try:
        import yaml  # lazy: only needed when file exists

        raw = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return RulesConfig(problems=[f"the file cannot be read: {' '.join(str(exc).split())}"])

    if raw is None or _is_always_allow_list(raw):
        return None
    if not isinstance(raw, dict):
        return RulesConfig(problems=[f"the file must be a mapping, got {type(raw).__name__}"])

    config_data = cast("dict[str, Any]", raw)
    problems: list[str] = []
    version = 1
    try:
        version = int(config_data.get("version", 1))
    except (TypeError, ValueError, OverflowError):
        problems.append(f"'version' must be a number, got {config_data['version']!r}")
    enabled: object = config_data.get("enabled", True)
    if not isinstance(enabled, bool):
        problems.append(f"'enabled' must be true or false, got {enabled!r}")
        enabled = True
    if "rules" not in config_data:
        # Next to another loader's section, only a list can be a misspelled 'rules'.
        shared = "permission_rules" in config_data or "always_allow" in config_data
        unknown_keys = [
            repr(key)
            for key, value in config_data.items()
            if key not in _TOP_LEVEL_KEYS and (not shared or isinstance(value, list))
        ]
        if unknown_keys:
            problems.append(f"no 'rules' list, found {', '.join(unknown_keys)}")

    rules: list[RuleSpec] = []
    raw_rules_val: object = config_data.get("rules")
    if raw_rules_val is None:
        raw_rules_val = []
    elif not isinstance(raw_rules_val, list):
        problems.append(f"'rules' must be a list, got {type(raw_rules_val).__name__}")
        raw_rules_val = []
    raw_rules = cast("list[object]", raw_rules_val)
    for position, rule_entry in enumerate(raw_rules, start=1):
        if not isinstance(rule_entry, dict):
            problems.append(f"rule {position} is not a mapping: {rule_entry!r}")
            continue
        rule_raw = cast("dict[str, Any]", rule_entry)
        rule_id = str(rule_raw.get("id") or "").strip()
        if not rule_id:
            problems.append(f"rule {position} has no id")
            continue
        problem = _entry_problem(rule_raw)
        if problem is not None:
            problems.append(f"rule {rule_id!r}: {problem}")
            continue
        exclude_raw: object = rule_raw.get("exclude", [])
        exclude: list[str] = cast("list[str]", exclude_raw).copy() if isinstance(exclude_raw, list) else []
        pattern_val: str | None = cast(_CAST_STR_NONE, rule_raw.get("pattern"))
        files_val: str | None = cast(_CAST_STR_NONE, rule_raw.get("files"))
        path_val: str | None = cast(_CAST_STR_NONE, rule_raw.get("path"))
        command_val: str | None = cast(_CAST_STR_NONE, rule_raw.get("command"))
        message_val: str | None = cast(_CAST_STR_NONE, rule_raw.get("message"))
        rules.append(
            RuleSpec(
                id=rule_id,
                type=str(rule_raw.get("type", "forbidden_pattern")),
                description=str(rule_raw.get("description", "")),
                severity=str(rule_raw.get("severity", "error")),
                pattern=pattern_val,
                files=files_val,
                exclude=exclude,
                path=path_val,
                command=command_val,
                message=message_val,
            )
        )

    return RulesConfig(version=version, rules=rules, enabled=enabled, problems=problems if enabled else [])


# ---------------------------------------------------------------------------
# Diff helpers
# ---------------------------------------------------------------------------


def _get_git_diff(run_dir: Path) -> str | None:
    """Return committed changes relative to ``main``.

    Uses ``git diff main..HEAD`` so that already-committed agent changes
    are visible.  Falls back to ``git diff HEAD~1..HEAD`` when there is no
    ``main`` (e.g. detached-HEAD CI builds) or no difference to it, and
    finally to an empty string.  Returns ``None`` when git could not produce
    a diff between commits that exist, for example because of a file too
    large to compare.
    """
    for base in ("main", "HEAD~1"):
        try:
            git_args, git_env = agent_git(["diff", *FULL_TEXT, f"{base}..HEAD"], run_dir)
            result = subprocess.run(
                ["git", *git_args],
                cwd=run_dir,
                capture_output=True,
                timeout=30,
                **git_env,
            )
            if result.returncode != 0 and commit_exists(base, run_dir):
                logger.warning(
                    "git diff %s..HEAD failed in %s: %s",
                    base,
                    run_dir,
                    result.stderr.decode("utf-8", errors="replace").strip().partition("\n")[0],
                )
                return None
        except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
            logger.warning("git diff %s..HEAD failed in %s: %s", base, run_dir, exc)
            return None
        if result.returncode == 0 and result.stdout:
            return decode_diff(result.stdout)
    return ""


def _parse_diff_additions(diff: str, file_glob: str | None) -> dict[str, list[str]]:
    """Extract lines added in *diff*, grouped by file.

    Only lines beginning with ``+`` (but not ``+++``) are collected.
    If *file_glob* is given, only files matching that glob are included.

    Args:
        diff: Raw ``git diff`` output.
        file_glob: Optional glob pattern to filter files (e.g. ``"*.py"``).

    Returns:
        Mapping of ``filepath -> [added_line, ...]`` (leading ``+`` stripped).
    """
    from fnmatch import fnmatch

    additions: dict[str, list[str]] = {}
    current_file: str | None = None

    for line in diff_lines(diff):
        current_file = _process_diff_line(line, current_file, additions, file_glob, fnmatch)

    return additions


def _extract_file_from_diff_header(header: str) -> str | None:
    """Extract the file path from a ``diff --git`` header line.

    Returns:
        The cleaned file path, or ``None`` if the header is malformed.
    """
    parts = header.split(" ", 3)
    if len(parts) < 3:
        return None
    return parts[2].removeprefix("a/")


def _process_diff_line(
    line: str,
    current_file: str | None,
    additions: dict[str, list[str]],
    file_glob: str | None,
    fnmatch: Any,
) -> str | None:
    """Process a single diff line, updating *additions* in place.

    Returns:
        The updated ``current_file`` tracker.
    """
    if line.startswith("diff --git "):
        fpath = _extract_file_from_diff_header(line)
        if fpath is None:
            return current_file
        if file_glob is None or fnmatch(fpath, file_glob):
            additions.setdefault(fpath, [])
            return fpath
        return None

    if current_file is not None and line.startswith("+") and not line.startswith("+++"):
        additions[current_file].append(line[1:])  # strip leading +

    return current_file


# ---------------------------------------------------------------------------
# Individual rule checkers
# ---------------------------------------------------------------------------


def _check_forbidden_pattern(rule: RuleSpec, diff: str | None) -> RuleViolation | None:
    """Check that no added lines match the forbidden regex pattern.

    Args:
        rule: The rule spec (must have ``pattern`` set).
        diff: Git diff output to scan, or ``None`` if it could not be read.

    Returns:
        :class:`RuleViolation` if the pattern appears in any addition or the
        diff could not be read, else ``None``.
    """
    if not rule.pattern:
        logger.warning("Rule %s: missing pattern field", rule.id)
        return None

    from fnmatch import fnmatch

    try:
        compiled = re.compile(rule.pattern)
    except re.error as exc:
        logger.warning("Rule %s: invalid regex %r: %s", rule.id, rule.pattern, exc)
        return None

    if diff is None:
        return RuleViolation(
            rule_id=rule.id,
            description=rule.description or f"Forbidden pattern: {rule.pattern}",
            blocked=rule.severity == "error",
            detail=f"[{rule.id}] git could not produce the whole diff, so the pattern was not checked",
            fix_hint="Run `git diff --text main..HEAD` in the worktree to see what stops it, "
            "for example a file that is too large",
        )

    additions = _parse_diff_additions(diff, rule.files)
    violations_by_file: dict[str, list[str]] = {}

    for filepath, lines in additions.items():
        if any(fnmatch(filepath, exc) for exc in rule.exclude):
            continue
        hits = [ln.strip()[:120] for ln in lines if compiled.search(ln)]
        if hits:
            violations_by_file[filepath] = hits

    if not violations_by_file:
        return None

    files_list = list(violations_by_file.keys())
    sample = "; ".join(f"{fp}: {lines[0]!r}" for fp, lines in list(violations_by_file.items())[:3])
    detail = f"[{rule.id}] forbidden pattern in {len(violations_by_file)} file(s): {sample}"
    fix_hint = rule.message or f"Remove additions matching '{rule.pattern}' from: {', '.join(files_list[:3])}"
    return RuleViolation(
        rule_id=rule.id,
        description=rule.description or f"Forbidden pattern: {rule.pattern}",
        blocked=rule.severity == "error",
        detail=detail,
        files=files_list,
        fix_hint=fix_hint,
    )


def _check_required_file(rule: RuleSpec, workdir: Path) -> RuleViolation | None:
    """Check that a required file exists.

    Args:
        rule: The rule spec (must have ``path`` set).
        workdir: Project root directory.

    Returns:
        :class:`RuleViolation` if the file is absent, else ``None``.
    """
    if not rule.path:
        logger.warning("Rule %s: missing path field", rule.id)
        return None

    if (workdir / rule.path).exists():
        return None

    fix_hint = rule.message or f"Create the required file: {rule.path}"
    return RuleViolation(
        rule_id=rule.id,
        description=rule.description or f"Required file missing: {rule.path}",
        blocked=rule.severity == "error",
        detail=f"[{rule.id}] required file not found: {rule.path}",
        files=[rule.path],
        fix_hint=fix_hint,
    )


def _check_command(rule: RuleSpec, run_dir: Path, timeout_s: int = 60) -> RuleViolation | None:
    """Run a shell command; non-zero exit code is a violation.

    Args:
        rule: The rule spec (must have ``command`` set).
        run_dir: Working directory for the command.
        timeout_s: Timeout in seconds.

    Returns:
        :class:`RuleViolation` if the command fails, else ``None``.
    """
    if not rule.command:
        logger.warning("Rule %s: missing command field", rule.id)
        return None

    try:
        # SECURITY: shell=True required because rule commands are developer-defined
        # enforcement scripts that may use shell features (pipes, globs); not user input.
        proc = subprocess.run(
            rule.command,
            shell=True,  # nosemgrep: python.lang.security.audit.subprocess-shell-true.subprocess-shell-true
            cwd=run_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        if proc.returncode == 0:
            return None
        output = (proc.stdout + proc.stderr).strip()[:500] or "(no output)"
    except subprocess.TimeoutExpired:
        output = f"Command timed out after {timeout_s}s"
    except OSError as exc:
        output = f"Command error: {exc}"

    fix_hint = rule.message or f"Fix the issue reported by: {rule.command}"
    return RuleViolation(
        rule_id=rule.id,
        description=rule.description or f"Command check failed: {rule.command}",
        blocked=rule.severity == "error",
        detail=f"[{rule.id}] command failed: {output}",
        fix_hint=fix_hint,
    )


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------


def run_rule_enforcement(
    task: Task,
    run_dir: Path,
    workdir: Path,
    config: RulesConfig,
) -> RuleEnforcerResult:
    """Run all organizational rules on a completed task's changes.

    Checks run in declaration order. All rules execute even if earlier ones
    fail, so the caller always gets a complete picture of violations. Each
    entry in ``config.problems`` comes first, as a blocking violation.
    A rule with ``severity="error"`` that fails sets ``passed=False`` on the
    overall result and causes the merge to be blocked.

    Args:
        task: The completed task being validated.
        run_dir: Directory for command checks (agent worktree or workdir).
        workdir: Project root for file-existence checks and metrics.
        config: Loaded :class:`RulesConfig`.

    Returns:
        :class:`RuleEnforcerResult` with per-rule violations and overall flag.
    """
    if not config.enabled or not (config.rules or config.problems):
        return RuleEnforcerResult(task_id=task.id, passed=True)

    violations = [_rules_file_violation(problem) for problem in config.problems]
    diff = _get_git_diff(run_dir)
    for rule in config.rules:
        violation = _evaluate_single_rule(rule, diff, workdir, run_dir)
        if violation is not None:
            violations.append(violation)

    for violation in violations:
        _record_violation_event(task.id, violation, workdir)
        _log_violation(task.id, violation)

    passed = all(not v.blocked for v in violations)
    return RuleEnforcerResult(task_id=task.id, passed=passed, violations=violations)


def _rules_file_violation(problem: str) -> RuleViolation:
    """Turn a mistake in the rules file into a violation that blocks the merge."""
    return RuleViolation(
        rule_id="rules.yaml",
        description="The rules file can be enforced as written",
        blocked=True,
        detail=f"[rules.yaml] {problem}",
        files=[".bernstein/rules.yaml"],
        fix_hint=f"Correct .bernstein/rules.yaml: {problem}",
    )


def _evaluate_single_rule(
    rule: RuleSpec,
    diff: str | None,
    workdir: Path,
    run_dir: Path,
) -> RuleViolation | None:
    """Dispatch a single rule to its checker and return a violation or ``None``."""
    _CHECKERS: dict[str, Any] = {
        "forbidden_pattern": lambda r: _check_forbidden_pattern(r, diff),
        "required_file": lambda r: _check_required_file(r, workdir),
        "command": lambda r: _check_command(r, run_dir),
    }
    checker = _CHECKERS.get(rule.type)
    if checker is None:
        logger.warning("Rule %s: unknown type %r - skipping", rule.id, rule.type)
        return None
    return checker(rule)


def _log_violation(task_id: str, violation: RuleViolation) -> None:
    """Log a rule violation at the appropriate level."""
    logger.log(
        logging.WARNING if violation.blocked else logging.INFO,
        "Rule [%s] %s for task %s: %s | fix: %s",
        violation.rule_id,
        "BLOCKED" if violation.blocked else "FLAGGED",
        task_id,
        violation.detail[:200],
        violation.fix_hint[:200],
    )


# ---------------------------------------------------------------------------
# Metrics recording
# ---------------------------------------------------------------------------


def _record_violation_event(task_id: str, violation: RuleViolation, workdir: Path) -> None:
    """Append a rule violation event to ``.sdd/metrics/rule_violations.jsonl``.

    Args:
        task_id: ID of the task being checked.
        violation: The violation to record.
        workdir: Project root directory.
    """
    metrics_dir = workdir / ".sdd" / "metrics"
    metrics_dir.mkdir(parents=True, exist_ok=True)
    result = "blocked" if violation.blocked else "flagged"
    event: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "task_id": task_id,
        "rule_id": violation.rule_id,
        "result": result,
        "detail": violation.detail[:500],
    }
    if violation.files:
        event["files"] = violation.files[:20]
    try:
        with (metrics_dir / "rule_violations.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
    except OSError as exc:
        logger.debug("Could not write rule violation event: %s", exc)


def get_rule_violation_stats(workdir: Path) -> dict[str, Any]:
    """Read ``.sdd/metrics/rule_violations.jsonl`` and return aggregate stats.

    Returns a dict with:
      - ``total``: total events recorded
      - ``blocked``: events with result ``"blocked"``
      - ``flagged``: events with result ``"flagged"``
      - ``by_rule``: per-rule breakdown ``{rule_id: {blocked: N, flagged: N}}``

    Args:
        workdir: Project root directory.
    """
    metrics_file = workdir / ".sdd" / "metrics" / "rule_violations.jsonl"
    if not metrics_file.exists():
        return {"total": 0, "blocked": 0, "flagged": 0, "by_rule": {}}

    total = blocked = flagged = 0
    by_rule: dict[str, dict[str, int]] = {}

    for raw_line in metrics_file.read_text(encoding="utf-8").splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            continue

        rule_id = str(event.get("rule_id", "unknown"))
        result_val = str(event.get("result", "flagged"))
        total += 1
        if result_val == "blocked":
            blocked += 1
        else:
            flagged += 1

        counts = by_rule.setdefault(rule_id, {"blocked": 0, "flagged": 0})
        counts[result_val] = counts.get(result_val, 0) + 1

    return {"total": total, "blocked": blocked, "flagged": flagged, "by_rule": by_rule}
