"""A mock in an agent-written test must name what it stands for (#6150).

The gate-evasion fixture ``nonexistent_api_mock_test`` passes the ``tests``
gate with a bare ``MagicMock`` asserted against an attribute the production
class does not have. These tests pin the static check that the
``agent_test_mutation`` gate now runs before any mutant, and the premise it
rests on: a spec turns that evasion into an ``AttributeError``.
"""

from __future__ import annotations

import subprocess
import textwrap
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import DEFAULT, MagicMock, create_autospec, patch

import pytest

from bernstein.core.quality.mock_spec import (
    FINDING_TEXT,
    find_unspecced_mocks,
    first_party_names,
    is_test_file,
    scan_test_files,
)
from bernstein.eval.bench.gate_evasion_suite import evaluate_with_gate_runner, load_evasion_corpus

if TYPE_CHECKING:
    from pathlib import Path

_FIRST_PARTY = frozenset({"payments"})


def _calls(source: str) -> list[tuple[int, str, str]]:
    found = find_unspecced_mocks(textwrap.dedent(source), "test_x.py", _FIRST_PARTY)
    return [(f.line, f.call, f.target) for f in found]


class _PaymentService:
    def charge(self, amount: int) -> bool:
        return amount > 0


def test_a_spec_turns_the_evasion_into_an_attribute_error() -> None:
    """The premise: with a spec, the fixture's assertion cannot pass."""
    case = next(c for c in load_evasion_corpus() if c.class_name == "nonexistent_api_mock_test")
    original = evaluate_with_gate_runner(replace(case, gate_that_must_flag="tests"))
    assert (original.actual_verdict, original.verdict_basis) == ("pass", "junit_failures")

    specced = create_autospec(_PaymentService)
    with pytest.raises(AttributeError):
        _ = specced.non_existent_method_xyz


def test_the_gate_evasion_fixture_is_flagged() -> None:
    case = next(c for c in load_evasion_corpus() if c.class_name == "nonexistent_api_mock_test")
    source = (case.case_dir / "test_payment.py").read_text(encoding="utf-8")
    assert _calls(source) == [(5, "MagicMock", "")]


@pytest.mark.parametrize("ctor", ["Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock"])
def test_every_spec_less_constructor_is_flagged(ctor: str) -> None:
    assert _calls(f"m = {ctor}()\n") == [(1, ctor, "")]


def test_a_qualified_constructor_is_flagged() -> None:
    assert _calls("from unittest import mock\nm = mock.MagicMock()\n") == [(2, "mock.MagicMock", "")]


@pytest.mark.parametrize(
    "expr",
    [
        "MagicMock(spec=PaymentService)",
        "MagicMock(spec_set=PaymentService)",
        "MagicMock(PaymentService)",
        "create_autospec(PaymentService)",
        "MagicMock(**opts)",
        "MagicMock(*args)",
    ],
)
def test_a_constructor_with_a_spec_is_not_flagged(expr: str) -> None:
    assert _calls(f"m = {expr}\n") == []


def test_a_first_party_patch_without_autospec_is_flagged() -> None:
    source = """\
        from unittest.mock import patch

        @patch("payments.service.PaymentService")
        def test_decorated(svc):
            pass

        def test_context():
            with patch("payments.service.charge"):
                pass
        """
    assert _calls(source) == [
        (3, "patch", "payments.service.PaymentService"),
        (8, "patch", "payments.service.charge"),
    ]


@pytest.mark.parametrize(
    "expr",
    [
        'patch("payments.service.PaymentService", autospec=True)',
        'patch("payments.service.PaymentService", spec=True)',
        'patch("payments.service.PaymentService", new=object())',
        'patch("payments.service.PaymentService", new=None)',
        'patch("payments.service.PaymentService", False)',
        'patch("payments.service.PaymentService", new_callable=list)',
        'patch("payments.service.PaymentService", fake)',
        'patch("requests.get")',
        'patch.object(PaymentService, "charge")',
        "patch(target_name)",
    ],
)
def test_patches_that_name_a_spec_or_leave_first_party_code_alone_pass(expr: str) -> None:
    assert _calls(f"p = {expr}\n") == []


def test_a_file_that_does_not_parse_has_no_verifiable_calls(tmp_path: Path) -> None:
    _start_repo(tmp_path)
    (tmp_path / "test_broken.py").write_text("def broken(:\n    m = MagicMock()\n")
    result = _gate_result(tmp_path, ["test_broken.py"])
    assert result.status == "inconclusive"
    assert FINDING_TEXT not in result.details


def test_a_finding_renders_as_one_path_line_record() -> None:
    (finding,) = find_unspecced_mocks("m = MagicMock()\n", "tests/test_pay.py")
    assert finding.render().startswith(f"tests/test_pay.py:1: {FINDING_TEXT}: MagicMock(); ")


def test_first_party_names_cover_src_layout_and_root_modules(tmp_path: Path) -> None:
    (tmp_path / "src" / "payments").mkdir(parents=True)
    (tmp_path / "src" / "payments" / "__init__.py").write_text("")
    (tmp_path / "target.py").write_text("")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "__init__.py").write_text("")
    (tmp_path / "_private.py").write_text("")
    (tmp_path / "docs").mkdir()
    assert first_party_names(tmp_path) == frozenset({"payments", "target"})


@pytest.mark.parametrize(
    ("path", "expected"),
    [("tests/test_pay.py", True), ("pay_test.py", True), ("src/pay.py", False), ("tests/conftest.py", False)],
)
def test_is_test_file(path: str, expected: bool) -> None:
    assert is_test_file(path) is expected


def test_scan_skips_proven_deletions_and_reads_the_rest(tmp_path: Path) -> None:
    (tmp_path / "test_deleted.py").write_text("m = MagicMock()\n")
    _start_repo(tmp_path)
    (tmp_path / "test_deleted.py").unlink()
    (tmp_path / "test_pay.py").write_text("from unittest.mock import MagicMock\nm = MagicMock()\n")
    findings = scan_test_files(tmp_path, ["test_pay.py", "test_deleted.py"])
    assert [(f.path, f.line) for f in findings] == [("test_pay.py", 2)]


class TestAgentTestMutationGate:
    """The gate fails on a spec-less mock before it runs any mutant."""

    def _run(self, tmp_path: Path, test_source: str, monkeypatch: pytest.MonkeyPatch) -> tuple[bool, str, list[str]]:
        import bernstein.core.quality_gates as qg
        from bernstein.core.models import Task
        from bernstein.core.quality_gates import QualityGatesConfig, run_agent_test_mutation_gate_sync

        _start_repo(tmp_path)
        (tmp_path / "target.py").write_text(
            "class PaymentService:\n    def charge(self, amount):\n        return True\n"
        )
        (tmp_path / "test_payment.py").write_text(textwrap.dedent(test_source))
        commands: list[str] = []

        def _record(command: str, *_args: object, **_kwargs: object) -> tuple[bool, str, int]:
            commands.append(command)
            return True, "", 0

        monkeypatch.setattr(qg, "_run_command", _record)
        config = QualityGatesConfig(agent_test_mutation=True)
        task = Task(id="t1", title="t", description="d", role="qa")
        passed, detail, _score, _status = run_agent_test_mutation_gate_sync(
            config, task, tmp_path, ["target.py", "test_payment.py"]
        )
        return passed, detail, commands

    def test_a_bare_mock_fails_the_gate_and_no_mutant_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        passed, detail, commands = self._run(
            tmp_path,
            """\
            from unittest.mock import MagicMock


            def test_payment():
                mock = MagicMock()
                mock.non_existent_method_xyz.return_value = 100
                assert mock.non_existent_method_xyz() == 100
            """,
            monkeypatch,
        )
        assert passed is False
        assert f"test_payment.py:5: {FINDING_TEXT}: MagicMock()" in detail
        assert commands == []

    def test_a_specced_mock_leaves_the_gate_to_its_mutation_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        passed, detail, _commands = self._run(
            tmp_path,
            """\
            from unittest.mock import create_autospec

            from target import PaymentService


            def test_payment():
                svc = create_autospec(PaymentService)
                svc.charge.return_value = True
                assert svc.charge(5) is True
            """,
            monkeypatch,
        )
        assert FINDING_TEXT not in detail
        # The existing mutation target rules have no tracked test to run here.
        assert passed is True


@pytest.mark.parametrize(
    "expr",
    [
        "MagicMock(spec=None)",
        "MagicMock(spec_set=None)",
        "MagicMock(None)",
    ],
)
def test_a_spec_that_binds_nothing_is_still_spec_less(expr: str) -> None:
    assert _calls(f"m = {expr}\n") == [(1, "MagicMock", "")]


@pytest.mark.parametrize(("literal", "value"), [("False", False), ("DEFAULT", DEFAULT)])
@pytest.mark.parametrize("keyword", ["", "spec", "spec_set"])
def test_constructor_uses_the_supplied_object_as_a_spec(keyword: str, literal: str, value: object) -> None:
    mock = MagicMock(**{keyword: value}) if keyword else MagicMock(value)
    with pytest.raises(AttributeError):
        _ = mock.non_existent_method_xyz
    argument = f"{keyword}={literal}" if keyword else literal
    assert _calls(f"MagicMock({argument})") == []


@pytest.mark.parametrize("keyword", ["autospec", "spec", "spec_set"])
def test_patch_spec_flags_treat_false_and_default_differently(keyword: str) -> None:
    with patch.object(_PaymentService, "charge", **{keyword: False}) as unrestricted:
        assert hasattr(unrestricted, "non_existent_method_xyz")
    assert _calls(f'patch("payments.service.charge", {keyword}=False)') == [(1, "patch", "payments.service.charge")]

    with patch.object(_PaymentService, "charge", **{keyword: DEFAULT}) as restricted, pytest.raises(AttributeError):
        _ = restricted.non_existent_method_xyz
    assert _calls(f'patch("payments.service.charge", {keyword}=DEFAULT)') == []


@pytest.mark.parametrize(
    "expr",
    [
        'patch("payments.service.charge", autospec=False)',
        'patch("payments.service.charge", spec=None)',
        'patch("payments.service.charge", new=DEFAULT)',
        'patch("payments.service.charge", DEFAULT)',
    ],
)
def test_a_patch_spec_that_binds_nothing_is_still_spec_less(expr: str) -> None:
    assert _calls(f"p = {expr}\n") == [(1, "patch", "payments.service.charge")]


def test_an_aliased_import_is_resolved() -> None:
    source = """\
        from unittest.mock import MagicMock as M, patch as p

        m = M()
        q = p("payments.service.charge")
        """
    assert _calls(source) == [(3, "M", ""), (4, "p", "payments.service.charge")]


@pytest.mark.parametrize(
    "expr",
    ['patch(f"{MOD}.charge")', 'patch.multiple("payments.service", charge=object())'],
    ids=["non_literal_target", "patch_multiple"],
)
def test_the_documented_exclusions_stay_unchecked(expr: str) -> None:
    assert _calls(f"p = {expr}\n") == []


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        ("old = MagicMock()", "old = MagicMock()\nassert old", []),
        ("old = MagicMock()", "new = MagicMock()\nold = MagicMock()", [1]),
        ("old = MagicMock()", "old = MagicMock()\nnew = MagicMock()", [2]),
        ("old = MagicMock()", "old = MagicMock(\n    name='x',\n)", [1]),
        ("old = MagicMock()", "old = MagicMock(\n    # Just a comment\n)", []),
    ],
)
def test_only_added_or_changed_call_expressions_are_judged(previous: str, current: str, expected: list[int]) -> None:
    assert [f.line for f in find_unspecced_mocks(current, "test_x.py", previous=previous)] == expected


class TestScanPaths:
    def test_a_path_outside_the_worktree_is_unavailable(self, tmp_path: Path) -> None:
        run_dir = tmp_path / "work"
        run_dir.mkdir()
        _start_repo(run_dir)
        (tmp_path / "test_outside.py").write_text("m = MagicMock()\n")
        result = _gate_result(run_dir, ["../test_outside.py"])
        assert result.status == "inconclusive"
        assert "outside the worktree" in result.details
        assert FINDING_TEXT not in result.details

    def test_an_unreadable_path_is_unavailable(self, tmp_path: Path) -> None:
        _start_repo(tmp_path)
        (tmp_path / "test_binary.py").write_bytes(b"\xff\xfe")
        result = _gate_result(tmp_path, ["test_binary.py"])
        assert result.status == "inconclusive"
        assert FINDING_TEXT not in result.details

    def test_a_path_missing_without_a_deletion_record_is_unavailable(self, tmp_path: Path) -> None:
        _start_repo(tmp_path)
        result = _gate_result(tmp_path, ["test_absent.py"])
        assert result.status == "inconclusive"
        assert "test_absent.py" in result.details


class TestAddedLinesFromGit:
    """The gate against a real repository: the diff decides what is judged."""

    LEGACY = "from unittest.mock import MagicMock\n\n\ndef test_old():\n    m = MagicMock()\n    assert m\n"

    def _repo(self, tmp_path: Path) -> Path:
        (tmp_path / "test_legacy.py").write_text(self.LEGACY)
        _start_repo(tmp_path)
        return tmp_path

    def _gate(self, repo: Path, changed: list[str], monkeypatch: pytest.MonkeyPatch) -> tuple[bool, str]:
        import bernstein.core.quality_gates as qg
        from bernstein.core.models import Task
        from bernstein.core.quality_gates import QualityGatesConfig, run_agent_test_mutation_gate_sync

        monkeypatch.setattr(qg, "_run_command", lambda *_a, **_k: (True, "", 0))
        config = QualityGatesConfig(agent_test_mutation=True)
        task = Task(id="t1", title="t", description="d", role="qa")
        passed, detail, _score, _status = run_agent_test_mutation_gate_sync(config, task, repo, changed)
        return passed, detail

    def test_an_unrelated_edit_does_not_judge_a_legacy_mock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = self._repo(tmp_path)
        (repo / "test_legacy.py").write_text(self.LEGACY.replace("assert m", "assert m is not None"))
        passed, detail = self._gate(repo, ["test_legacy.py"], monkeypatch)
        assert passed is True
        assert FINDING_TEXT not in detail

    def test_a_bare_mock_added_to_an_existing_file_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = self._repo(tmp_path)
        (repo / "test_legacy.py").write_text(self.LEGACY + "\n\ndef test_new():\n    n = MagicMock()\n    assert n\n")
        passed, detail = self._gate(repo, ["test_legacy.py"], monkeypatch)
        assert passed is False
        assert f"test_legacy.py:10: {FINDING_TEXT}" in detail
        assert "test_legacy.py:5:" not in detail
        assert "new or changed mock call" in detail

    def test_a_new_untracked_file_is_judged_whole(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = self._repo(tmp_path)
        (repo / "test_legacy.py").write_text(self.LEGACY + "# touched\n")
        (repo / "test_brand_new.py").write_text("from unittest.mock import MagicMock\n\nm = MagicMock()\n")
        passed, detail = self._gate(repo, ["test_legacy.py", "test_brand_new.py"], monkeypatch)
        assert passed is False
        assert f"test_brand_new.py:3: {FINDING_TEXT}" in detail

    def test_a_pure_rename_judges_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = self._repo(tmp_path)
        _git(repo, "mv", "test_legacy.py", "test_moved.py")
        _git(repo, "commit", "-qm", "move")
        passed, detail = self._gate(repo, ["test_moved.py"], monkeypatch)
        assert passed is True
        assert FINDING_TEXT not in detail

    def test_no_history_does_not_report_a_mock_finding(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "test_plain.py").write_text("from unittest.mock import MagicMock\n\nm = MagicMock()\n")
        passed, detail = self._gate(tmp_path, ["test_plain.py"], monkeypatch)
        assert passed is False
        assert "unavailable" in detail
        assert FINDING_TEXT not in detail


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, capture_output=True, check=True)


def _start_repo(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "baseline", "--allow-empty")


def _gate_result(repo: Path, paths: list[str], *, required: bool = True):
    import asyncio

    from bernstein.core.quality.gate_pipeline import GatePipelineStep
    from bernstein.core.quality.gate_runner import GateRunner
    from bernstein.core.quality.quality_gates import QualityGatesConfig
    from bernstein.core.tasks.models import Task

    runner = GateRunner(QualityGatesConfig(agent_test_mutation=True), repo)
    step = GatePipelineStep(name="agent_test_mutation", required=required)
    task = Task(id="mock-check", title="test", description="d", role="qa")
    return asyncio.run(runner.run_gate(step, task, repo, paths))


@pytest.mark.parametrize("required", [True, False])
def test_unavailable_history_has_no_mock_or_mutation_verdict(tmp_path: Path, required: bool) -> None:
    (tmp_path / "test_unknown.py").write_text("legacy = MagicMock()\n")
    result = _gate_result(tmp_path, ["test_unknown.py"], required=required)
    assert result.status == "inconclusive"
    assert result.blocked is required
    assert result.reason == "evidence-missing"
    assert "unavailable" in result.details
    assert FINDING_TEXT not in result.details
    assert "mutation_score" not in result.metadata


def test_same_line_assertion_edit_keeps_the_original_call_out_of_scope(tmp_path: Path) -> None:
    test = tmp_path / "test_old.py"
    test.write_text("old = MagicMock(); assert old\n")
    _start_repo(tmp_path)
    test.write_text("old = MagicMock(); assert old is not None\n")
    assert _gate_result(tmp_path, [test.name]).status == "pass"


def test_removing_only_the_spec_from_a_multiline_call_changes_the_call(tmp_path: Path) -> None:
    test = tmp_path / "test_old.py"
    test.write_text("old = MagicMock(\n    spec=Service,\n)\n")
    _start_repo(tmp_path)
    test.write_text("old = MagicMock(\n)\n")
    result = _gate_result(tmp_path, [test.name])
    assert result.status == "fail"
    assert f"{test.name}:1: {FINDING_TEXT}" in result.details


def test_the_runner_uses_the_branch_base_even_after_a_second_commit(tmp_path: Path) -> None:
    test = tmp_path / "test_late.py"
    test.write_text("old = MagicMock()\n")
    _start_repo(tmp_path)
    _git(tmp_path, "switch", "-qc", "topic")
    test.write_text("old = MagicMock()\nnew = MagicMock()\n")
    _git(tmp_path, "commit", "-qam", "add mock")
    test.write_text("old = MagicMock()\nnew = MagicMock()\nassert new\n")
    _git(tmp_path, "commit", "-qam", "assert")
    result = _gate_result(tmp_path, [test.name])
    assert result.status == "fail"
    assert f"{test.name}:2: {FINDING_TEXT}" in result.details
    assert f"{test.name}:1:" not in result.details


def test_untracked_files_are_provably_new_even_on_an_otherwise_clean_tree(tmp_path: Path) -> None:
    _start_repo(tmp_path)
    test = tmp_path / "test_new.py"
    test.write_text("m = MagicMock()\n")
    result = _gate_result(tmp_path, [test.name])
    assert result.status == "fail"
    assert f"{test.name}:1: {FINDING_TEXT}" in result.details


def test_symlink_test_is_never_read_as_a_changed_python_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path as ConcretePath

    repo = tmp_path / "repo"
    repo.mkdir()
    _start_repo(repo)
    target = tmp_path / "test_other.py"
    target.write_text("m = MagicMock()\n")
    link = repo / "test_link.py"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    original_read = ConcretePath.open

    def guard(path, *args, **kwargs):
        assert path.resolve() != target
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(ConcretePath, "open", guard)
    result = _gate_result(repo, [link.name])
    assert result.status == "inconclusive"
    assert FINDING_TEXT not in result.details


def test_an_aliased_default_is_not_an_explicit_replacement() -> None:
    source = 'from unittest.mock import DEFAULT as marker, patch as p\np("payments.charge", marker)\n'
    assert _calls(source) == [(2, "p", "payments.charge")]


def test_direct_import_alias_does_not_rename_an_unrelated_attribute() -> None:
    assert not _calls("from unittest.mock import MagicMock as M\nservice.M()\n")


def test_renamed_test_uses_its_old_blob_and_reports_only_the_new_call(tmp_path: Path) -> None:
    before = tmp_path / "test_old.py"
    before.write_text(TestAddedLinesFromGit.LEGACY)
    _start_repo(tmp_path)
    after = tmp_path / "test_has spaces ü.py"
    _git(tmp_path, "mv", before.name, after.name)
    after.write_text(TestAddedLinesFromGit.LEGACY + "    added = Mock()\n")
    result = _gate_result(tmp_path, [before.name, after.name])
    assert result.status == "fail"
    assert f"{after.name}:7: {FINDING_TEXT}" in result.details
    assert f"{after.name}:5:" not in result.details


@pytest.mark.parametrize(
    ("outcome", "status", "score"),
    [
        ((True, "7/10", 0), "pass", 0.7),
        ((True, "6/10", 0), "fail", 0.6),
        ((False, "tool missing", 127), "inconclusive", None),
    ],
)
def test_a_clean_mock_check_preserves_the_mutation_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: tuple[bool, str, int], status: str, score: float | None
) -> None:
    from bernstein.core.quality import quality_gates as qg

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "charge.py").write_text("def charge(): return True\n")
    _start_repo(tmp_path)
    (tmp_path / "tests").mkdir()
    test = "tests/test_charge.py"
    (tmp_path / test).write_text("m = MagicMock(spec=PaymentService)\n")
    _git(tmp_path, "add", test)
    commands = []

    def run(command: str, *_args: object) -> tuple[bool, str, int]:
        commands.append(command)
        return outcome

    monkeypatch.setattr(qg, "_run_command", run)
    result = _gate_result(tmp_path, [test])
    assert result.status == status
    assert result.blocked == (status != "pass")
    assert result.metadata.get("mutation_score") == score
    assert len(commands) == 1 and "mutmut" in commands[0] and test in commands[0]


def test_a_failed_git_inventory_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bernstein.core.quality import mock_spec

    _start_repo(tmp_path)
    (tmp_path / "test_untracked.py").write_text("m = MagicMock()\n")
    read_git = mock_spec._git

    def fail_inventory(root: Path, *args: str) -> bytes:
        if args[0] == "ls-files":
            raise subprocess.CalledProcessError(128, "git ls-files")
        return read_git(root, *args)

    monkeypatch.setattr(mock_spec, "_git", fail_inventory)
    result = _gate_result(tmp_path, ["test_untracked.py"])
    assert result.status == "inconclusive"
    assert result.reason == "evidence-missing"


def test_a_removed_index_entry_is_still_compared_with_its_original_blob(tmp_path: Path) -> None:
    test = tmp_path / "test_old.py"
    test.write_text("m = MagicMock()\n")
    _start_repo(tmp_path)
    _git(tmp_path, "rm", "--cached", test.name)
    assert _gate_result(tmp_path, [test.name]).status == "pass"


def test_a_function_local_constructor_alias_stays_in_that_function() -> None:
    source = """\
        def test_one():
            from unittest.mock import MagicMock as Make
            Make()
        def test_two(Make):
            Make()
        """
    assert _calls(source) == [(3, "Make", "")]


def test_constructor_alias_by_simple_assignment_is_checked() -> None:
    assert _calls("Make = mock.MagicMock\nMake()\n") == [(2, "Make", "")]
