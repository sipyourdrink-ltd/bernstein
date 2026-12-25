"""Rule-based permission engine: evaluate deny/ask/allow rules against tool calls.

Loads permission rules from ``.bernstein/rules.yaml`` (under the
``permission_rules:`` key) and evaluates them against tool name and
structured inputs using glob-style matching.  First matching rule wins.

Rule precedence: rules are evaluated in declaration order.  The first
rule whose patterns match the tool call determines the outcome.  If no
rule matches, the default action is ``ask`` (escalate to human).

Example ``.bernstein/rules.yaml`` section::

    permission_rules:
      - id: deny-force-push
        action: deny
        tool: Bash
        command: "git push *--force*"
        description: "Block force pushes"

      - id: allow-read-src
        action: allow
        tool: Read
        path: "src/**"

      - id: ask-write-config
        action: ask
        tool: Write
        path: "*.yaml"
"""

from __future__ import annotations

import base64
import difflib
import fnmatch
import itertools
import json
import logging
import os
import re
import sys
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Sequence

    from bernstein.core.security.permission_mode import PermissionMode

from bernstein.core.security.policy_engine import DecisionType, PermissionDecision

logger = logging.getLogger(__name__)


class RuleAction(StrEnum):
    """Permission rule action - maps to DecisionType."""

    DENY = "deny"
    ASK = "ask"
    ALLOW = "allow"


class RuleSeverity(StrEnum):
    """Rule severity level.  Higher severity is harder to relax."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


_ACTION_TO_DECISION: dict[RuleAction, DecisionType] = {
    RuleAction.DENY: DecisionType.DENY,
    RuleAction.ASK: DecisionType.ASK,
    RuleAction.ALLOW: DecisionType.ALLOW,
}


@dataclass(frozen=True)
class PermissionRule:
    """A single permission rule loaded from configuration.

    Attributes:
        id: Unique rule identifier (e.g. ``deny-force-push``).
        action: What to do when this rule matches: deny, ask, or allow.
        tool: Glob pattern matched against the tool name (case-insensitive).
            Use ``"*"`` to match any tool.
        path: Optional glob pattern matched against file path arguments
            (``path``, ``file_path`` fields in tool input).
        command: Optional glob pattern matched against command strings
            (``command`` field in tool input, typically for Bash tools).
        description: Human-readable description of the rule's purpose.
    """

    id: str
    action: RuleAction
    tool: str = "*"
    path: str | None = None
    command: str | None = None
    description: str = ""
    severity: RuleSeverity = RuleSeverity.MEDIUM


@dataclass
class RuleMatch:
    """Result of evaluating a tool call against the permission rule engine.

    Attributes:
        matched: Whether any rule matched.
        rule_id: ID of the matching rule (None if no match).
        action: The action from the matching rule (None if no match).
        reason: Human-readable explanation of the match.
    """

    matched: bool
    rule_id: str | None = None
    action: RuleAction | None = None
    reason: str = ""


@dataclass
class PermissionRuleEngine:
    """Evaluates tool calls against a list of permission rules.

    Rules are checked in declaration order.  The first rule whose
    patterns all match the tool call determines the outcome.
    """

    rules: list[PermissionRule] = field(default_factory=list[PermissionRule])

    def evaluate(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        mode: PermissionMode | None = None,
    ) -> RuleMatch:
        """Evaluate a tool call against all rules (first match wins).

        When *mode* is provided, the matched rule's action is filtered through
        the permission mode hierarchy - relaxed severities become ``allow``.

        Args:
            tool_name: Name of the tool being invoked (e.g. ``"Bash"``).
            tool_input: Tool invocation arguments dict.
            mode: Optional permission mode for severity relaxation.

        Returns:
            A :class:`RuleMatch` with the outcome.  If no rule matches,
            ``matched`` is False.
        """
        for rule in self.rules:
            if self._matches(rule, tool_name, tool_input):
                action = rule.action
                if mode is not None:
                    from bernstein.core.security.permission_mode import effective_action

                    action = effective_action(mode, action, rule.severity)
                return RuleMatch(
                    matched=True,
                    rule_id=rule.id,
                    action=action,
                    reason=(f"Permission rule '{rule.id}' matched: {rule.description or rule.action.value}"),
                )
        return RuleMatch(matched=False, reason="No permission rule matched")

    def evaluate_to_decision(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        mode: PermissionMode | None = None,
    ) -> PermissionDecision | None:
        """Evaluate and return a :class:`PermissionDecision`, or None if no match.

        Args:
            tool_name: Name of the tool being invoked.
            tool_input: Tool invocation arguments dict.
            mode: Optional permission mode for severity relaxation.

        Returns:
            A ``PermissionDecision`` when a rule matches, else ``None``.
        """
        result = self.evaluate(tool_name, tool_input, mode=mode)
        if not result.matched or result.action is None:
            return None
        return PermissionDecision(
            type=_ACTION_TO_DECISION[result.action],
            reason=result.reason,
        )

    @staticmethod
    def _matches(
        rule: PermissionRule,
        tool_name: str,
        tool_input: dict[str, Any],
    ) -> bool:
        """Check whether a single rule matches a tool call.

        All specified patterns must match (logical AND).  Unspecified
        patterns (None) are treated as wildcards.
        """
        # Tool name match (case-insensitive glob)
        if not _glob_match(rule.tool, tool_name, case_insensitive=True):
            return False

        # Path match - check path-like fields in tool input
        if rule.path is not None:
            path_value = _extract_path(tool_input)
            if path_value is None or not _glob_match(rule.path, path_value):
                return False

        # Command match - check command field in tool input
        if rule.command is not None:
            cmd_value = tool_input.get("command")
            if not isinstance(cmd_value, str) or not _glob_match(rule.command, cmd_value):
                return False

        return True


def _glob_match(pattern: str, value: str, *, case_insensitive: bool = False) -> bool:
    """Match *value* against a glob *pattern*.

    Supports standard fnmatch glob syntax (``*``, ``?``, ``[seq]``).
    The ``**`` segment is expanded to match across path separators
    (e.g. ``src/**`` matches ``src/foo/bar.py``).

    Args:
        pattern: Glob pattern string.
        value: Value to test.
        case_insensitive: Whether to ignore case when matching.

    Returns:
        True if the pattern matches the value.
    """
    if case_insensitive:
        pattern = pattern.lower()
        value = value.lower()

    # fnmatch.fnmatch doesn't handle ** for deep path matching,
    # so we handle the common src/** pattern explicitly.
    if "**" in pattern:
        # Convert ** to a regex: ** matches any number of path segments
        regex = _glob_to_regex(pattern)
        return re.fullmatch(regex, value) is not None

    return fnmatch.fnmatch(value, pattern)


def _glob_consume_char(pattern: str, i: int, n: int) -> tuple[str, int]:
    """Consume one glob token starting at *i* and return (regex_fragment, new_index)."""
    ch = pattern[i]
    if ch == "*" and i + 1 < n and pattern[i + 1] == "*":
        # ** matches anything including path separators
        i += 2
        if i < n and pattern[i] == "/":
            i += 1
        return ".*", i
    if ch == "*":
        return "[^/]*", i + 1
    if ch == "?":
        return "[^/]", i + 1
    if ch == "[":
        j = i + 1
        while j < n and pattern[j] != "]":
            j += 1
        return pattern[i : j + 1], j + 1
    return re.escape(ch), i + 1


def _glob_to_regex(pattern: str) -> str:
    """Convert a glob pattern with ``**`` support to a regex string."""
    parts: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        fragment, i = _glob_consume_char(pattern, i, n)
        parts.append(fragment)
    return "".join(parts)


def _extract_path(tool_input: dict[str, Any]) -> str | None:
    """Extract a file path from tool input, checking common field names."""
    for field_name in ("file_path", "path", "filepath"):
        value = tool_input.get(field_name)
        if isinstance(value, str) and value:
            return value
    return None


# ---------------------------------------------------------------------------
# YAML loading
# ---------------------------------------------------------------------------


def load_permission_rules(workdir: Path) -> PermissionRuleEngine:
    """Load permission rules from ``.bernstein/rules.yaml``.

    Rules are read from the ``permission_rules:`` key in the file.
    If the file does not exist or has no ``permission_rules`` section,
    returns an engine with an empty rule list.

    Args:
        workdir: Project root directory.

    Returns:
        A :class:`PermissionRuleEngine` populated with loaded rules.
    """
    rules_path = workdir / ".bernstein" / "rules.yaml"
    if not rules_path.exists():
        return PermissionRuleEngine()

    try:
        import yaml

        raw = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to load permission rules from %s: %s", rules_path, exc)
        return PermissionRuleEngine()

    if not isinstance(raw, dict):
        return PermissionRuleEngine()

    raw_map = cast("dict[str, Any]", raw)
    raw_rules: object = raw_map.get("permission_rules", [])
    if not isinstance(raw_rules, list):
        return PermissionRuleEngine()

    return PermissionRuleEngine(rules=_parse_rules(cast("list[object]", raw_rules)))


def _parse_rules(raw_rules: list[object]) -> list[PermissionRule]:
    """Parse raw YAML entries into PermissionRule objects."""
    parsed: list[PermissionRule] = []
    for entry in raw_rules:
        if not isinstance(entry, dict):
            logger.warning("Skipping non-mapping permission rule: %r", entry)
            continue
        rule_raw = cast("dict[str, Any]", entry)

        rule_id = str(rule_raw.get("id", "")).strip()
        if not rule_id:
            logger.warning("Skipping permission rule with empty id: %r", rule_raw)
            continue

        action_str = str(rule_raw.get("action", "")).strip().lower()
        if action_str not in ("deny", "ask", "allow"):
            logger.warning(
                "Skipping permission rule '%s': invalid action '%s'",
                rule_id,
                action_str,
            )
            continue

        action = RuleAction(action_str)
        tool = str(rule_raw.get("tool", "*")).strip()
        path_val: str | None = cast("str | None", rule_raw.get("path"))
        command_val: str | None = cast("str | None", rule_raw.get("command"))
        description = str(rule_raw.get("description", ""))

        severity_str = str(rule_raw.get("severity", "medium")).strip().lower()
        try:
            severity = RuleSeverity(severity_str)
        except ValueError:
            logger.warning(
                "Invalid severity '%s' in rule '%s', defaulting to medium",
                severity_str,
                rule_id,
            )
            severity = RuleSeverity.MEDIUM

        parsed.append(
            PermissionRule(
                id=rule_id,
                action=action,
                tool=tool,
                path=path_val,
                command=command_val,
                description=description,
                severity=severity,
            )
        )
    return parsed


# ---------------------------------------------------------------------------
# Enforcement: the strict loader and the decision the tool-call hook takes
# ---------------------------------------------------------------------------

_RULE_KEYS = frozenset({"id", "action", "tool", "path", "command", "description", "severity"})

#: Tools besides ``Bash`` that run the shell command in ``command``.
_SHELL_TOOLS = ("Monitor", "PowerShell")

#: Directories that hold one checkout per name, made by Bernstein or Claude Code.
_WORKTREE_HOMES = ((".claude", "worktrees"), (".sdd", "worktrees"), (".sdd", "workspaces"))

#: Filesystems on these platforms ignore case by default, so a deny written in
#: one case must also hold for the same file named in another.
_CASE_BLIND = sys.platform in ("darwin", "win32")


class PermissionRulesError(ValueError):
    """``permission_rules:`` cannot be applied as written."""


def _rule_problems(position: int, entry: object) -> list[str]:
    if not isinstance(entry, dict):
        return [f"permission rule {position} is not a mapping: {entry!r}"]
    raw = cast("dict[str, Any]", entry)
    rule_id = str(raw.get("id") or "").strip()
    name = f"permission rule '{rule_id}'" if rule_id else f"permission rule {position}"
    problems = [] if rule_id else [f"{name} has no 'id'"]
    unknown = sorted(str(key) for key in raw if key not in _RULE_KEYS)
    if unknown:
        problems.append(f"{name} has unknown keys: {', '.join(unknown)}")
    if str(raw.get("action", "")).strip().lower() not in tuple(RuleAction):
        problems.append(f"{name}: 'action' must be deny, ask or allow, got {raw.get('action')!r}")
    if str(raw.get("severity", "medium")).strip().lower() not in tuple(RuleSeverity):
        problems.append(f"{name}: unknown 'severity' {raw.get('severity')!r}")
    for key in ("tool", "path", "command"):
        if key in raw and (not isinstance(raw[key], str) or not raw[key].strip()):
            problems.append(f"{name}: '{key}' must be a non-empty string")
    return problems


def check_permission_rules_file(workdir: Path) -> tuple[list[PermissionRule], list[str]]:
    """Read ``permission_rules:`` and report every entry that cannot be applied.

    Unlike :func:`load_permission_rules`, which skips what it cannot read, this
    returns the mistakes so that a caller can refuse to go on.

    Args:
        workdir: Operator's project root.

    Returns:
        ``(rules, problems)``. ``rules`` is empty whenever ``problems`` is not.
    """
    import yaml

    rules_path = workdir / ".bernstein" / "rules.yaml"
    try:
        raw = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], []
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return [], [f"the file cannot be read: {exc}"]
    if raw is None:
        return [], []
    if not isinstance(raw, dict):
        return [], ["the file is not a mapping"]
    sections = cast("dict[str, Any]", raw)
    misspelt = [
        str(key)
        for key in sections
        if key != "permission_rules"
        and difflib.SequenceMatcher(None, str(key).lower().replace("-", "_"), "permission_rules").ratio() > 0.9
    ]
    if misspelt:
        return [], [f"unknown section '{misspelt[0]}': the rules belong under 'permission_rules'"]
    entries: object = sections.get("permission_rules")
    if entries is None:
        return [], []
    if not isinstance(entries, list):
        return [], ["'permission_rules' must be a list"]
    items = cast("list[object]", entries)
    problems = [p for position, entry in enumerate(items, start=1) for p in _rule_problems(position, entry)]
    return ([], problems) if problems else (_parse_rules(items), [])


def require_permission_rules(workdir: Path) -> list[PermissionRule]:
    """Return the project's permission rules, or refuse if any cannot be applied.

    Raises:
        PermissionRulesError: Naming the file and every faulty rule.
    """
    rules, problems = check_permission_rules_file(workdir)
    if problems:
        path = workdir / ".bernstein" / "rules.yaml"
        raise PermissionRulesError(f"Cannot apply {path}: {'; '.join(problems)}")
    return rules


def blocking_rule_ids(rules: Sequence[PermissionRule]) -> list[str]:
    """Return the ids of rules that need a tool call to be stopped (deny, ask)."""
    return [rule.id for rule in rules if rule.action is not RuleAction.ALLOW]


def encode_rules(rules: Sequence[PermissionRule]) -> str:
    """Encode *rules* as one shell-safe token for the hook command line."""
    payload = json.dumps([asdict(rule) for rule in rules], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_rules(token: str) -> list[PermissionRule]:
    """Inverse of :func:`encode_rules`. Raises ``ValueError`` on a damaged token."""
    rows: object = json.loads(base64.urlsafe_b64decode(token.encode("ascii")))
    if not isinstance(rows, list) or not rows:
        raise ValueError("no permission rules in token")
    return _parse_rules(cast("list[object]", rows))


def _relative_to_tree(target: Path, trees: Sequence[Path]) -> str:
    for tree in trees:
        for base in (tree, tree.resolve()):
            if target != base and target.is_relative_to(base):
                return target.relative_to(base).as_posix()
    return target.as_posix()


def _within_checkouts(target: Path) -> list[str]:
    """Return *target* relative to each nested checkout that holds it, innermost first.

    Every level is given, not only the innermost, so that a directory an agent
    makes up to look like a checkout cannot hide an outer one.
    """
    parts = target.parts
    return [
        Path(*parts[index + 3 :]).as_posix()
        for index in range(len(parts) - 4, -1, -1)
        if (parts[index].lower(), parts[index + 1].lower()) in _WORKTREE_HOMES
    ]


#: Where one command of a shell line ends. ``2>&1`` and ``&>`` are redirections.
_SEPARATOR = r"&&|\|\||[;|\n]|(?<![<>])&(?!>)"

#: One step over a shell line that does not look for separators inside quotes.
_QUOTED_OR_CUT = re.compile(rf"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|(?P<cut>{_SEPARATOR})|(?P<open>["'])""", re.DOTALL)


def _join_continuations(command: str) -> str:
    """Turn each backslash-newline continuation into a space.

    An even run of backslashes is literal text, so the newline after it stays.
    """
    return re.sub(r"(?<!\\)((?:\\\\)*)\\\n", r"\1 ", command)


def _unquoted_parts(command: str) -> list[str]:
    """Split only at separators outside quotes; nothing when a quote is left open."""
    parts: list[str] = []
    start = 0
    for token in _QUOTED_OR_CUT.finditer(command):
        if token["open"]:
            return []
        if token["cut"]:
            parts.append(command[start : token.start()])
            start = token.end()
    parts.append(command[start:])
    return [part.strip() for part in parts if part.strip()]


def _command_parts(command: str) -> list[str]:
    """Split a shell line where one command ends and the next begins.

    Quotes are not parsed, so a separator inside quotes also cuts.
    """
    parts = [part.strip() for part in re.split(_SEPARATOR, command)]
    return [part for part in parts if part] or [command.strip()]


def _path_forms(raw: str, trees: Sequence[Path], cwd: Path) -> tuple[list[str], list[str]]:
    """Return ``(where it really points, every way it can be named)`` for *raw*.

    A relative path is resolved against *cwd*, where the call is made. A path
    inside any of *trees* is also given relative to it, which is the form
    a rule such as ``src/vault/*`` is written in.
    """
    path = Path(raw).expanduser()
    absolute = path if path.is_absolute() else cwd / path
    lexical = Path(os.path.normpath(absolute))
    real = Path(os.path.realpath(absolute))
    actual = [_relative_to_tree(real, trees), real.as_posix()]
    nested = [*_within_checkouts(lexical), *_within_checkouts(real)]
    named = [raw, lexical.as_posix(), _relative_to_tree(lexical, trees), *actual, *nested]
    return actual, list(dict.fromkeys(named))


def match_tool_call(
    rules: Sequence[PermissionRule],
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    trees: Sequence[Path],
    cwd: Path | None = None,
) -> RuleMatch:
    """Return the first rule that applies to one tool call.

    A deny or ask rule applies when any way of naming the target matches, so a
    ``..``, an absolute path or a symlink cannot step around it. An allow rule
    applies only when the place the path really points to matches, so the same
    tricks cannot widen it. A deny or ask rule written for ``Bash`` also covers
    the other tools that run a shell command.

    A deny or ask command pattern is tried on the whole line and on each command
    chained in it, cut both with and without regard to quotes. An allow applies
    only when every part matches, cut without regard to quotes.

    Args:
        rules: Rules in declaration order.
        tool_name: Tool being called.
        tool_input: Its arguments.
        trees: The agent's worktree first, then other roots rules are relative to.
        cwd: Directory the call is made from; the worktree when not given.
    """
    raw = _extract_path(tool_input) or tool_input.get("notebook_path")
    actual, named = _path_forms(raw, trees, cwd or trees[0]) if isinstance(raw, str) and raw else ([], [])
    command = tool_input.get("command")
    for rule in rules:
        strict = rule.action is not RuleAction.ALLOW
        forms: list[str | None] = list(named if strict else actual) or [None]
        tried = rule
        values: list[object] = [command]
        if isinstance(command, str):
            joined = _join_continuations(command)
            if strict:
                # Every reading is tried, so joining lines can only add matches.
                values = [command.strip(), joined.strip(), *_command_parts(command)]
                values += [*_command_parts(joined), *_unquoted_parts(joined)]
            else:
                # A backslash continues neither a comment nor a PowerShell line.
                literal = tool_name == "PowerShell" or "#" in command
                values = [*_command_parts(command if literal else joined)]
        if rule.path is not None:
            tried = replace(rule, path=os.path.expanduser(rule.path.removeprefix("./")))
        if strict and _CASE_BLIND and tried.path is not None:
            tried = replace(tried, path=tried.path.lower())
            forms = [form.lower() if form else form for form in forms]
        if strict and tried.command is not None:
            # ``**`` is path syntax; in a command it would stop ``*`` at a slash.
            tried = replace(tried, command=re.sub(r"\*{2,}/?", "*", tried.command))
        engine = PermissionRuleEngine(rules=[tried])
        names = [tool_name]
        if strict and tool_name in _SHELL_TOOLS and isinstance(command, str):
            names.append("Bash")
        hits = (
            any(
                engine.evaluate(name, {"file_path": form, "command": value}).matched
                for name, form in itertools.product(names, forms)
            )
            for value in values
        )
        if any(hits) if strict else all(hits):
            return RuleMatch(
                matched=True,
                rule_id=rule.id,
                action=rule.action,
                reason=f"Permission rule '{rule.id}': {rule.description or rule.action.value}",
            )
    return RuleMatch(matched=False, reason="No permission rule matched")


def operator_root_for(workdir: Path) -> Path:
    """Return the project that owns *workdir*.

    Agents work under ``<project>/.sdd/worktrees/`` or ``.sdd/workspaces/``,
    while the rules an operator wrote sit in ``<project>/.bernstein/``.
    """
    parts = workdir.resolve().parts
    for index in range(1, len(parts) - 1):
        if parts[index] == ".sdd" and parts[index + 1] in ("worktrees", "workspaces"):
            return Path(*parts[:index])
    return workdir
