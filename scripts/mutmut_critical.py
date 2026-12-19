#!/usr/bin/env python
"""Per-module mutation tester for a fixed critical-path module list.

The repo-wide mutmut config doesn't compose cleanly with our heavyweight
``tests/conftest.py`` (it imports the whole orchestrator); the existing
``scripts/mutmut_lineage.py`` runner side-steps that by applying a small
set of mutation operators directly to a target file and re-running a
focused test suite. This script generalises that harness to a fixed set
of critical-path modules so CI can gate mutation score per-module.

Targets and per-module thresholds live in :data:`MODULES` below. Each
entry pairs one source file with the unit-test path(s) that should kill
mutations in that file. A module is "passing" when

    kill_rate >= threshold

where ``kill_rate = killed / total`` and ``total = killed + survivors``
(timeouts are recorded separately and do not affect the kill rate;
a material fraction of timeouts marks the run as unmeasured).

CLI:

    python scripts/mutmut_critical.py                # all modules
    python scripts/mutmut_critical.py --only NAME    # one module
    python scripts/mutmut_critical.py --list         # list module keys
    python scripts/mutmut_critical.py --json PATH    # write summary JSON

Exit codes:

    0 - every module met its threshold
    1 - at least one module below threshold (gate failed)
    2 - baseline tests fail (cannot trust mutation results); a timed-out
        baseline exits the same way with ``baseline_timeout`` in the JSON
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import time
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

#: Per-mutant pytest cap. The baseline run gets a share of the module's
#: own ``budget_seconds`` (see :func:`_mutate_module`) instead of this
#: constant: a baseline is one run, a mutant run is one of many, and one
#: constant for both is what made a slow suite fatal (issue #5570).
_MUTANT_RUN_TIMEOUT = 180


@dataclass(frozen=True)
class Module:
    """One critical-path module under mutation gate."""

    key: str
    source: str  # repo-relative
    tests: tuple[str, ...]  # repo-relative test paths
    threshold: float  # required kill rate (0..1)
    budget_seconds: int  # wall-clock budget for this module
    max_candidates: int = 80  # cap per-file candidates to bound wall-clock
    note: str = ""  # short rationale / scope marker
    sample_across_file: bool = False  # opt in without changing other modules' historical samples


# Fixed critical-path modules. Paths verified against the worktree layout
# (see CLAUDE.md "Module map"). Thresholds start at 0.70 per TC-D brief -
# this is the *gate setup* PR, scores get raised once humans backfill
# tests for any module that falls short.
MODULES: tuple[Module, ...] = (
    Module(
        key="claim_next",
        source="src/bernstein/core/tasks/claim.py",
        tests=("tests/unit/test_claim_next.py",),
        threshold=0.70,
        budget_seconds=1200,
        max_candidates=80,
        note="Atomic file-backed claim primitive (issue #1292).",
    ),
    Module(
        key="audit_log",
        source="src/bernstein/core/security/audit.py",
        tests=(
            "tests/unit/test_audit_chain_byteflip_regression.py",
            "tests/unit/test_audit_key.py",
            "tests/unit/test_audit_log_mutation_kill.py",
            "tests/unit/test_audit_log_chain_verifier_invariants.py",
        ),
        threshold=0.70,
        budget_seconds=1200,
        max_candidates=80,
        note=("HMAC-chained audit log writer."),
    ),
    Module(
        key="audit_integrity",
        source="src/bernstein/core/security/audit_integrity.py",
        tests=(
            "tests/unit/test_audit_integrity.py",
            "tests/unit/test_audit_integrity_mutation_kill.py",
        ),
        threshold=0.70,
        budget_seconds=900,
        max_candidates=60,
        note="Audit log integrity verifier on startup.",
    ),
    Module(
        key="lineage_gate",
        source="src/bernstein/core/lineage/gate.py",
        # The four files that exercise the admission gate through `check`,
        # plus the adversarial suite that attacks the same invariants. The
        # directory has 707 tests and takes ~154s; these four have 76 and take
        # ~7s, so the baseline stops paying for 631 tests that cannot kill a
        # single mutant in gate.py (issue #5595).
        tests=(
            "tests/unit/lineage/test_gate.py",
            "tests/unit/lineage/test_provenance_gate.py",
            "tests/unit/lineage/test_sensitivity.py",
            "tests/unit/security/test_lineage_adversarial.py",
        ),
        threshold=0.75,
        budget_seconds=900,
        max_candidates=60,
        note="Lineage v1 admission gate. Baseline ~7s over 76 tests (was ~154s over 707).",
    ),
    Module(
        key="lineage_tips",
        source="src/bernstein/core/lineage/tips.py",
        # The five files that actually detect a break in tips.py, plus the two
        # that import it. Measured, not guessed: seeding `compute_tips`,
        # `detect_forks` and `_group_by_path` with degenerate returns and
        # running the whole of tests/unit/lineage/ fails exactly
        # test_tips, test_gate, test_cli, test_conflict_cli and
        # test_artifact_uri_boundaries. test_merge and test_signed_write_golden
        # import tips without asserting on it and are kept as headroom, so a
        # mutation on a line none of the five reaches is still seen.
        #
        # The directory has 706 tests and takes ~92s; these seven have 158 and
        # take ~11s. That gap is not the tests -- 76s of the 89s is per-test
        # autouse-fixture teardown, ~108ms on every test, against 11.3s of
        # actual test work. The baseline therefore paid for 548 tests that
        # cannot kill a single mutant, once for the baseline and again for
        # every mutant run (#5595).
        tests=(
            "tests/unit/lineage/test_tips.py",
            "tests/unit/lineage/test_gate.py",
            "tests/unit/lineage/test_cli.py",
            "tests/unit/lineage/test_conflict_cli.py",
            "tests/unit/lineage/test_artifact_uri_boundaries.py",
            "tests/unit/lineage/test_merge.py",
            "tests/unit/lineage/test_signed_write_golden.py",
        ),
        threshold=0.75,
        budget_seconds=600,
        max_candidates=60,
        note="Lineage v1 tip tracker. Baseline ~11s over 158 tests (was ~92s over 706).",
    ),
    Module(
        key="lineage_merge",
        source="src/bernstein/core/lineage/merge.py",
        tests=(
            "tests/unit/lineage/test_merge.py",
            "tests/unit/lineage/test_merge_provenance.py",
        ),
        threshold=0.75,
        budget_seconds=900,
        max_candidates=60,
        note=(
            "Lineage v1 merge resolution. Tests narrowed to merge-specific "
            "files so the baseline does not run the full lineage suite "
            "(issue #5595)."
        ),
    ),
    Module(
        key="config_seed_parser",
        source="src/bernstein/core/config/seed_parser.py",
        tests=(
            "tests/unit/test_config_schema.py",
            "tests/unit/test_seed_parser_mutation_kill.py",
            "tests/unit/test_seed_team_manifest.py",
        ),
        threshold=0.70,
        budget_seconds=1200,
        max_candidates=80,
        note="bernstein.yaml seed parser + ${ENV} reference resolution.",
    ),
    Module(
        key="sandbox_eval",
        source="src/bernstein/core/security/sandbox_eval.py",
        tests=(
            "tests/unit/test_sandbox_eval.py",
            "tests/unit/test_sandbox_eval_mutation_kill.py",
        ),
        threshold=0.70,
        budget_seconds=900,
        max_candidates=60,
        note=(
            "Sandbox session lifecycle and repo URL validation. Scored 19/60 on the lifecycle tests"
            " alone; the kill file pins the published limits, the solution-pack table, the elapsed"
            " clock, both session caps at their boundary and every transition guard."
        ),
    ),
    Module(
        key="policy_engine",
        source="src/bernstein/core/security/policy_engine.py",
        tests=(
            "tests/unit/test_policy_engine.py",
            "tests/unit/test_decision_graph.py",
            "tests/unit/security/test_policy_engine_mutation_kill.py",
        ),
        threshold=0.70,
        budget_seconds=900,
        max_candidates=60,
        note=(
            "Rego/YAML policy evaluation and decision graph precedence. Scored 27/60 on the two"
            " example-driven files; the kill file pins precedence in both insertion orders, the"
            " bypass rule, the empty-directory and OPA-missing branches, the YAML loader and every"
            " comparison operator at its boundary."
        ),
    ),
    Module(
        key="compliance_policies",
        source="src/bernstein/core/security/compliance_policies.py",
        tests=(
            "tests/unit/test_compliance_policies.py",
            "tests/unit/security/test_compliance_policies_mutation_kill.py",
        ),
        threshold=0.70,
        budget_seconds=1200,
        max_candidates=80,
        note=(
            "Compliance policy library with 50+ Rego rules across frameworks. Scored 3/80 on the"
            " catalogue-shape tests alone (#6471); the kill file pins input defaults, every check's"
            " conjunction and thresholds, the retention observer and the catalogue text."
        ),
    ),
    Module(
        key="audit_pack",
        source="src/bernstein/core/security/audit_pack.py",
        tests=(
            "tests/unit/security/test_audit_pack_staged_write.py",
            "tests/unit/security/test_audit_pack_tail_digest.py",
            "tests/unit/security/test_audit_pack_hmac_tail_digest.py",
            "tests/unit/security/test_audit_pack_mutation_kill.py",
        ),
        threshold=0.70,
        budget_seconds=900,
        max_candidates=60,
        note=(
            "SOC 2 evidence pack: resolvers, staleness, rendering and staged write. "
            "Gated against the staged-write tests alone it scored 2/60, since nothing "
            "else in the file was reached (#6471)."
        ),
    ),
    Module(
        key="journal_verify",
        source="src/bernstein/core/replay/journal.py",
        tests=(
            "tests/unit/core/replay/test_journal_resume.py",
            "tests/unit/core/replay/test_journal_identity.py",
            "tests/unit/core/replay/test_journal_event_count_cache.py",
            "tests/unit/core/replay/test_journal_tail_repair.py",
            "tests/unit/core/replay/test_journal_undecodable.py",
            "tests/unit/core/replay/test_journal_verify_mutation_kill.py",
            "tests/unit/test_event_journal.py",
            "tests/unit/test_journal_spine_seal.py",
        ),
        threshold=0.70,
        budget_seconds=1800,
        max_candidates=120,
        # The prefix now ends in descriptor handling, before either verifier.
        sample_across_file=True,
        note="Replay journal verifier (issue #3654): verify_journal / verify_events.",
    ),
)

# (search, replace) pairs applied one-at-a-time per line. Mirrors the
# small high-signal set used by scripts/mutmut_lineage.py.
MUTATIONS: tuple[tuple[str, str], ...] = (
    (" < ", " <= "),
    (" <= ", " < "),
    (" > ", " >= "),
    (" >= ", " > "),
    (" == ", " != "),
    (" != ", " == "),
    (" and ", " or "),
    (" or ", " and "),
    ("True", "False"),
    ("False", "True"),
    ("not ", ""),
    (" 0", " 1"),
    (" 1", " 2"),
    (" 2", " 1"),
    ("[]", "[None]"),
    ("return True", "return False"),
    ("return False", "return True"),
    ("len(", "0 * len("),
)

#: Subset of :data:`MUTATIONS` that flips an English boolean word rather than
#: a code operator. Excluded on pure f-string-literal lines - see
#: :func:`_is_fstring_literal_continuation`.
_PROSE_WORD_MUTATIONS: frozenset[tuple[str, str]] = frozenset({(" and ", " or "), (" or ", " and "), ("not ", "")})


def _is_fstring_literal_continuation(line: str) -> bool:
    """Whether *line* is entirely (part of) an f-string literal, no code.

    A physical source line whose stripped text begins with ``f"`` or ``f'``
    is, by Python's grammar, one piece of a string-literal token - either a
    continuation line of a multi-line implicit concatenation (the style this
    codebase uses for long f-string messages, one literal segment per line
    inside the enclosing parens) or a lone literal. It cannot carry any other
    expression or statement on the same line.

    :data:`_PROSE_WORD_MUTATIONS` on such a line therefore only reword the
    rendered text of a log line or exception message - never program logic -
    so a mutation gate measuring verifier *behaviour* gains nothing by
    proposing them, and every caller downstream would otherwise need to pin
    exact message wording to kill what is really a copy-edit, not a defect.
    Candidates on every other line (including the ``{expr}`` portions
    embedded in an f-string, which sit on their own line only when the
    expression itself is multi-line - rare in this codebase) are unaffected.
    """
    stripped = line.lstrip()
    return stripped.startswith(('f"', "f'"))


@dataclass
class ModuleResult:
    key: str
    total: int = 0
    killed: int = 0
    timeouts: int = 0
    survivors: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    threshold: float = 0.0
    baseline_ok: bool = True
    baseline_timeout: bool = False  # baseline run exceeded its budget (distinct from a failing baseline)
    timed_out: bool = False  # wall-clock budget exceeded mid-run

    @property
    def kill_rate(self) -> float:
        return (self.killed / self.total) if self.total else 0.0

    @property
    def timeout_rate(self) -> float:
        return (self.timeouts / self.total) if self.total else 0.0

    @property
    def unmeasured(self) -> bool:
        """A run with a material fraction of timed-out mutants (>= 20%) is untrustworthy."""
        return self.total > 0 and self.timeout_rate >= 0.20

    @property
    def passed(self) -> bool:
        return self.baseline_ok and not self.unmeasured and self.kill_rate >= self.threshold

    def to_dict(self) -> dict[str, object]:
        return {
            "module": self.key,
            "total": self.total,
            "killed": self.killed,
            "timeouts": self.timeouts,
            "survivors": self.survivors,
            "kill_rate": round(self.kill_rate, 4),
            "threshold": self.threshold,
            "passed": self.passed,
            "baseline_ok": self.baseline_ok,
            "baseline_timeout": self.baseline_timeout,
            "unmeasured": self.unmeasured,
            "elapsed_seconds": round(self.elapsed_seconds, 1),
            "budget_exceeded": self.timed_out,
        }


def _run_tests(test_paths: tuple[str, ...], timeout: int = _MUTANT_RUN_TIMEOUT) -> bool:
    """Return True iff tests pass (i.e. mutation NOT killed)."""
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-x",
            "-q",
            "--no-cov",
            "-p",
            "no:cacheprovider",
            *test_paths,
        ],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return res.returncode == 0


def _baseline_timeout_seconds(mod: Module) -> int:
    """Wall-clock budget for a module's baseline pytest run.

    A quarter of the module's own ``budget_seconds`` - a baseline is one
    run of the suite, while a mutant run is one of many inside the same
    budget - floored at the per-mutant cap so the baseline never gets a
    smaller allowance than a single mutant (issue #5570).
    """

    return max(mod.budget_seconds // 4, _MUTANT_RUN_TIMEOUT)


def _mutant_timeout_seconds(mod: Module) -> int:
    """Wall-clock budget for an individual mutant pytest run.

    Derived from the module's own ``budget_seconds`` floored at the
    per-mutant cap, matching the baseline allowance so a slow suite is not
    capped at a flat constant (issue #5621).
    """

    return max(mod.budget_seconds // 4, _MUTANT_RUN_TIMEOUT)


@dataclass(frozen=True)
class Candidate:
    line_no: int  # zero-based
    line: str
    search: str
    replace: str
    column: int

    def mutated_line(self) -> str:
        return self.line[: self.column] + self.replace + self.line[self.column + len(self.search) :]


def _sample_code(target: Path, limit: int) -> list[Candidate]:
    """Sample evenly across executable sites, including both ends of a long module.

    Python tokenizes f-string expressions as code. Target those exact columns
    so an earlier copy of the operator in prose on the same line is untouched.
    """
    source = target.read_text()
    lines = source.splitlines(keepends=True)
    pool: list[Candidate] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type not in (tokenize.OP, tokenize.NAME, tokenize.NUMBER):
            continue
        row, column = token.start
        line = lines[row - 1]
        if line.lstrip().startswith("@") or (line.rstrip().endswith(",") and "=" in line and "(" not in line):
            continue
        # Match complete names. True/False already cover return literals.
        # Keep decimal mutations without producing invalid 1o755 or 1x400.
        key = token.string
        if token.type == tokenize.NUMBER and key.isdecimal():
            key = key[0]
        elif key == "[":
            key = "[]"
        elif key == "len":
            key = "len("
        for search, replace in MUTATIONS:
            start = column - (len(search) - len(search.lstrip()))
            if key == search.strip() and start >= 0 and line.startswith(search, start):
                pool.append(Candidate(row - 1, line, search, replace, start))
    if limit <= 1 or len(pool) <= limit:
        return pool[:limit]
    return [pool[i * (len(pool) - 1) // (limit - 1)] for i in range(limit)]


def _candidates(target: Path, limit: int, *, sample_across_file: bool = False) -> list[Candidate]:
    if sample_across_file:
        return _sample_code(target, limit)
    out: list[Candidate] = []
    text = target.read_text().splitlines(keepends=True)
    in_docstring = False
    for i, line in enumerate(text):
        stripped = line.lstrip()
        triple_count = line.count('"""') + line.count("'''")
        if triple_count and triple_count % 2 == 1:
            in_docstring = not in_docstring
            continue
        if in_docstring or stripped.startswith("#") or stripped.startswith("@"):
            continue
        if line.rstrip().endswith(",") and "=" in line and "(" not in line:
            continue
        is_fstring_line = _is_fstring_literal_continuation(line)
        for search, replace in MUTATIONS:
            if search in line and search != replace:
                if is_fstring_line and (search, replace) in _PROSE_WORD_MUTATIONS:
                    continue
                out.append(Candidate(i, line, search, replace, line.index(search)))
        if len(out) >= limit:
            break
    return out[:limit]


def _mutate_module(mod: Module, *, verbose: bool = True) -> ModuleResult:
    res = ModuleResult(key=mod.key, threshold=mod.threshold)
    target = REPO / mod.source
    if not target.exists():
        print(f"[{mod.key}] missing source {target}; skipping", file=sys.stderr)
        res.baseline_ok = False
        return res

    if verbose:
        print(f"[{mod.key}] baseline tests: {mod.tests}", flush=True)
    try:
        baseline_passed = _run_tests(mod.tests, timeout=_baseline_timeout_seconds(mod))
    except subprocess.TimeoutExpired:
        print(f"[{mod.key}] baseline timed out - cannot trust mutation run", file=sys.stderr)
        res.baseline_ok = False
        res.baseline_timeout = True
        return res
    if not baseline_passed:
        print(f"[{mod.key}] baseline fails - cannot trust mutation run", file=sys.stderr)
        res.baseline_ok = False
        return res

    original = target.read_text()
    candidates = _candidates(target, mod.max_candidates, sample_across_file=mod.sample_across_file)
    if verbose:
        print(f"[{mod.key}] {len(candidates)} candidate(s); budget {mod.budget_seconds}s", flush=True)

    deadline = time.monotonic() + mod.budget_seconds
    try:
        for idx, candidate in enumerate(candidates):
            if time.monotonic() >= deadline:
                res.timed_out = True
                print(f"[{mod.key}] wall-clock budget exceeded after {idx} mutations", flush=True)
                break
            res.total += 1
            lines = original.splitlines(keepends=True)
            lines[candidate.line_no] = candidate.mutated_line()
            target.write_text("".join(lines))
            try:
                survived = _run_tests(mod.tests, timeout=_mutant_timeout_seconds(mod))
            except subprocess.TimeoutExpired:
                res.timeouts += 1
                if verbose:
                    print(f"  [{idx + 1}/{len(candidates)}] TIMEOUT line {candidate.line_no + 1}", flush=True)
                continue
            if survived:
                res.survivors.append(
                    f"{mod.source}:{candidate.line_no + 1} '{candidate.search}' -> '{candidate.replace}': "
                    f"{candidate.line.rstrip()}"
                )
                if verbose:
                    print(f"  [{idx + 1}/{len(candidates)}] SURVIVED line {candidate.line_no + 1}", flush=True)
            else:
                res.killed += 1
    finally:
        target.write_text(original)

    res.elapsed_seconds = mod.budget_seconds - max(deadline - time.monotonic(), 0.0)
    return res


def _print_summary(results: list[ModuleResult]) -> None:
    print()
    print("=== Mutation gate summary ===")
    print(f"{'module':<20} {'kill rate':>10} {'thr':>6} {'status':>8}  notes")
    for r in results:
        status = (
            "PASS" if r.passed else ("BASE-FAIL" if not r.baseline_ok else ("UNTRUSTED" if r.unmeasured else "FAIL"))
        )
        rate = f"{100 * r.kill_rate:5.1f}%" if r.total else "  n/a"
        thr = f"{100 * r.threshold:4.0f}%"
        suffix = (
            " (baseline timed out)"
            if r.baseline_timeout
            else (
                f" ({r.timeouts} timed out - unmeasured)"
                if r.unmeasured
                else (f" ({r.timeouts} timed out)" if r.timeouts else (" (budget exceeded)" if r.timed_out else ""))
            )
        )
        print(f"{r.key:<20} {rate:>10} {thr:>6} {status:>8}  {r.killed}/{r.total} killed{suffix}")
    for r in results:
        if r.survivors:
            print()
            print(f"Survivors in {r.key}:")
            for s in r.survivors:
                print(f"  - {s}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", help="Run a single module key", default=None)
    parser.add_argument("--list", action="store_true", help="List configured module keys and exit")
    parser.add_argument("--json", help="Write per-module summary JSON to this path", default=None)
    parser.add_argument("--quiet", action="store_true", help="Suppress per-mutation logs")
    args = parser.parse_args(argv)

    if args.list:
        for m in MODULES:
            print(f"{m.key}\t{m.source}\tthr={m.threshold:.2f}\tbudget={m.budget_seconds}s")
        return 0

    selected: tuple[Module, ...]
    if args.only:
        match = [m for m in MODULES if m.key == args.only]
        if not match:
            print(f"unknown module: {args.only!r}", file=sys.stderr)
            return 2
        selected = tuple(match)
    else:
        selected = MODULES

    results: list[ModuleResult] = []
    for mod in selected:
        results.append(_mutate_module(mod, verbose=not args.quiet))

    _print_summary(results)

    if args.json:
        Path(args.json).write_text(json.dumps([r.to_dict() for r in results], indent=2) + "\n")

    any_baseline_fail = any(not r.baseline_ok for r in results)
    if any_baseline_fail:
        return 2
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
