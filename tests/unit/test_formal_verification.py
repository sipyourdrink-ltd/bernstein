"""Unit tests for the formal verification gateway.

Tests cover:
- Z3 property checking (via Python eval fallback when z3-solver absent)
- Lean4 verification (subprocess mock)
- run_formal_verification() orchestration
- load_formal_verification_config() YAML parsing
- seed.py formal_verification parsing
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.formal_verification import (
    FormalProperty,
    FormalVerificationConfig,
    PropertyViolation,
    _build_context,
    _verify_python_eval,
    load_formal_verification_config,
    run_formal_verification,
)

if TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Minimal Task stub
# ---------------------------------------------------------------------------


@dataclass
class _FakeTask:
    """Minimal Task stub implementing the subset used by formal_verification."""

    id: str = "task-abc123"
    title: str = "Test task"
    result_summary: str | None = "Done"
    role: str = "backend"


def _fake_task(**kwargs: Any) -> Any:
    """Create a _FakeTask cast to Any to satisfy formal_verification signatures."""
    return _FakeTask(**kwargs)


# ---------------------------------------------------------------------------
# _build_context
# ---------------------------------------------------------------------------


class TestBuildContext:
    def test_defaults(self) -> None:
        task = _fake_task()
        ctx = _build_context(task)
        assert ctx["files_modified"] == 0
        assert ctx["test_passed"] is True
        assert ctx["has_result"] is True
        assert ctx["result_length"] == len("Done")
        assert ctx["title_length"] == len("Test task")

    def test_no_result_summary(self) -> None:
        task = _fake_task(result_summary=None)
        ctx = _build_context(task)
        assert ctx["has_result"] is False
        assert ctx["result_length"] == 0

    def test_files_modified_passed_through(self) -> None:
        task = _fake_task()
        ctx = _build_context(task, files_modified=7)
        assert ctx["files_modified"] == 7

    def test_test_passed_false(self) -> None:
        task = _fake_task()
        ctx = _build_context(task, test_passed=False)
        assert ctx["test_passed"] is False


# ---------------------------------------------------------------------------
# _verify_python_eval
# ---------------------------------------------------------------------------


class TestVerifyPythonEval:
    def _prop(self, invariant: str, name: str = "p") -> FormalProperty:
        return FormalProperty(name=name, invariant=invariant, checker="z3")

    def test_passing_invariant(self) -> None:
        prop = self._prop("files_modified > 0")
        context = {"files_modified": 5}
        result = _verify_python_eval(prop, context)
        assert result is None

    def test_violated_invariant(self) -> None:
        prop = self._prop("files_modified > 0")
        context = {"files_modified": 0}
        result = _verify_python_eval(prop, context)
        assert result is not None
        assert isinstance(result, PropertyViolation)
        assert result.property_name == "p"
        assert result.checker == "python_eval"

    def test_boolean_context(self) -> None:
        prop = self._prop("has_result")
        assert _verify_python_eval(prop, {"has_result": True}) is None
        violation = _verify_python_eval(prop, {"has_result": False})
        assert violation is not None

    def test_compound_expression(self) -> None:
        prop = self._prop("result_length > 0 and files_modified >= 0")
        ctx = {"result_length": 10, "files_modified": 0}
        assert _verify_python_eval(prop, ctx) is None

    def test_bad_expression_fails_closed(self) -> None:
        prop = self._prop("this is not python")
        result = _verify_python_eval(prop, {})
        assert result is not None
        assert "Invalid property" in result.detail

    def test_forbidden_names_unavailable(self) -> None:
        prop = self._prop("open")
        result = _verify_python_eval(prop, {})
        assert result is not None
        assert "Invalid property" in result.detail


# ---------------------------------------------------------------------------
# run_formal_verification - disabled / empty
# ---------------------------------------------------------------------------


class TestRunFormalVerificationGatekeeping:
    def _task(self) -> _FakeTask:
        return _fake_task()

    def test_disabled_config_skips(self, tmp_path: Path) -> None:
        config = FormalVerificationConfig(enabled=False, properties=[])
        result = run_formal_verification(self._task(), tmp_path, config)  # type: ignore[arg-type]
        assert result.skipped is True
        assert result.passed is True

    def test_empty_properties_skips(self, tmp_path: Path) -> None:
        config = FormalVerificationConfig(enabled=True, properties=[])
        result = run_formal_verification(self._task(), tmp_path, config)  # type: ignore[arg-type]
        assert result.skipped is True
        assert result.passed is True

    def test_task_id_in_result(self, tmp_path: Path) -> None:
        config = FormalVerificationConfig(enabled=False)
        result = run_formal_verification(self._task(), tmp_path, config)  # type: ignore[arg-type]
        assert result.task_id == "task-abc123"


# ---------------------------------------------------------------------------
# run_formal_verification - Z3 path (via python_eval fallback)
# ---------------------------------------------------------------------------


class TestRunFormalVerificationZ3:
    """Tests use the Python eval fallback (z3-solver may not be installed in CI)."""

    def _config(self, invariants: list[str]) -> FormalVerificationConfig:
        return FormalVerificationConfig(
            enabled=True,
            properties=[FormalProperty(name=f"prop_{i}", invariant=inv) for i, inv in enumerate(invariants)],
            block_on_violation=True,
        )

    def test_disallows_non_scalar_property_syntax(self, tmp_path: Path) -> None:
        config = self._config(["len([]) == 0"])
        result = run_formal_verification(_fake_task(), tmp_path, config)
        assert not result.passed
        assert len(result.violations) == 1

    def test_short_circuit_does_not_hide_unsupported_symbols(self, tmp_path: Path) -> None:
        config = self._config(["True or missing_symbol"])
        result = run_formal_verification(_fake_task(), tmp_path, config)
        assert not result.passed
        assert len(result.violations) == 1

    def test_all_pass(self, tmp_path: Path) -> None:
        task = _fake_task(result_summary="Done")
        config = self._config(["result_length > 0", "has_result"])
        result = run_formal_verification(task, tmp_path, config, files_modified=1)  # type: ignore[arg-type]
        assert result.passed is True
        assert result.violations == []
        assert result.properties_checked == 2

    def test_violation_detected(self, tmp_path: Path) -> None:
        task = _fake_task(result_summary="")
        config = self._config(["result_length > 0"])
        result = run_formal_verification(task, tmp_path, config)  # type: ignore[arg-type]
        assert result.passed is False
        assert len(result.violations) == 1
        assert result.violations[0].property_name == "prop_0"

    def test_partial_violation(self, tmp_path: Path) -> None:
        task = _fake_task(result_summary="x")
        # First property passes, second fails
        config = self._config(["result_length > 0", "files_modified > 0"])
        result = run_formal_verification(task, tmp_path, config, files_modified=0)  # type: ignore[arg-type]
        assert result.passed is False
        assert result.properties_checked == 2
        assert len(result.violations) == 1
        assert result.violations[0].property_name == "prop_1"

    def test_block_on_violation_false_still_records(self, tmp_path: Path) -> None:
        task = _fake_task(result_summary="")
        config = FormalVerificationConfig(
            enabled=True,
            properties=[FormalProperty(name="p", invariant="result_length > 0")],
            block_on_violation=False,  # warn-only
        )
        result = run_formal_verification(task, tmp_path, config)  # type: ignore[arg-type]
        # Violations are still recorded regardless of block_on_violation
        assert result.passed is False
        assert len(result.violations) == 1

    def test_missing_native_libz3_on_import_falls_back_to_python_eval(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """sdist z3-solver without native libz3 raises Z3Exception at import time."""
        import builtins
        import sys
        import types

        class Z3Exception(Exception):
            pass

        z3types_mod = types.ModuleType("z3.z3types")
        z3types_mod.Z3Exception = Z3Exception  # type: ignore[attr-defined]
        real_import = builtins.__import__

        def fake_import(
            name: str,
            globals_: dict[str, Any] | None = None,
            locals_: dict[str, Any] | None = None,
            fromlist: tuple[str, ...] = (),
            level: int = 0,
        ) -> Any:
            if name == "z3" or name.startswith("z3."):
                sys.modules["z3.z3types"] = z3types_mod
                print("Could not find libz3.dylib; consider adding the directory containing it")
                raise Z3Exception("libz3.dylib not found.")
            return real_import(name, globals_, locals_, fromlist, level)

        for mod_name in [k for k in sys.modules if k == "z3" or k.startswith("z3.")]:
            monkeypatch.delitem(sys.modules, mod_name, raising=False)
        monkeypatch.setattr(builtins, "__import__", fake_import)

        passing = run_formal_verification(
            _fake_task(result_summary="Done"),
            tmp_path,
            self._config(["result_length > 0", "has_result"]),
            files_modified=1,
        )
        assert passing.passed is True
        assert passing.violations == []
        assert capsys.readouterr().out == ""

        failing = run_formal_verification(
            _fake_task(result_summary=""),
            tmp_path,
            self._config(["result_length > 0"]),
        )
        assert failing.passed is False
        assert len(failing.violations) == 1
        assert failing.violations[0].checker == "python_eval"

    def test_oserror_loading_z3_falls_back_to_python_eval(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import builtins
        import sys

        real_import = builtins.__import__

        def fake_import(
            name: str,
            globals_: dict[str, Any] | None = None,
            locals_: dict[str, Any] | None = None,
            fromlist: tuple[str, ...] = (),
            level: int = 0,
        ) -> Any:
            if name == "z3" or name.startswith("z3."):
                raise OSError("dlopen(libz3.dylib): incompatible architecture")
            return real_import(name, globals_, locals_, fromlist, level)

        for mod_name in [k for k in sys.modules if k == "z3" or k.startswith("z3.")]:
            monkeypatch.delitem(sys.modules, mod_name, raising=False)
        monkeypatch.setattr(builtins, "__import__", fake_import)

        result = run_formal_verification(
            _fake_task(result_summary="Done"),
            tmp_path,
            self._config(["result_length > 0"]),
        )
        assert result.passed is True
        assert result.violations == []

    def test_unexpected_z3_solver_error_still_fails_closed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import sys
        import types

        class Z3Exception(Exception):
            pass

        fake_z3 = types.ModuleType("z3")

        class BrokenSolver:
            def set(self, *_args: Any) -> None:
                pass

            def add(self, *_args: Any) -> None:
                pass

            def check(self) -> Any:
                raise Z3Exception("internal solver failure")

        fake_z3.Solver = BrokenSolver  # type: ignore[attr-defined]
        fake_z3.Not = lambda x: x  # type: ignore[attr-defined]
        fake_z3.BoolVal = lambda x: x  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "z3", fake_z3)

        result = run_formal_verification(
            _fake_task(result_summary="Done"),
            tmp_path,
            self._config(["result_length > 0"]),
        )
        assert result.passed is False
        assert len(result.violations) == 1
        assert result.violations[0].detail == "Verifier failed to check property"


# ---------------------------------------------------------------------------
# run_formal_verification - Lean4 path (subprocess mocked)
# ---------------------------------------------------------------------------


class TestRunFormalVerificationLean4:
    @pytest.fixture(autouse=True)
    def configured_image(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BERNSTEIN_FORMAL_LEAN_IMAGE", "lean-fixture")

    def _lean4_prop(self, invariant: str = "True") -> FormalProperty:
        return FormalProperty(name="lean_prop", invariant=invariant, checker="lean4")

    def test_lean4_pass_when_cli_succeeds(self, tmp_path: Path) -> None:
        task = _fake_task()
        config = FormalVerificationConfig(enabled=True, properties=[self._lean4_prop()])
        with patch("bernstein.core.sandbox.isolated_process.run_isolated") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
            result = run_formal_verification(task, tmp_path, config)  # type: ignore[arg-type]
        assert result.passed is True

    def test_lean4_compiles_lemmas_from_readonly_proof_root(self, tmp_path: Path) -> None:
        (tmp_path / "Facts.lean").write_text("def value : Nat := 1")
        property = FormalProperty("example", "value = 1", "lean4", "Facts.lean")
        config = FormalVerificationConfig(properties=[property])
        with patch("bernstein.core.sandbox.isolated_process.run_isolated") as run:
            run.return_value = MagicMock(returncode=0, stdout=b"")
            result = run_formal_verification(_fake_task(), tmp_path, config)
        assert result.passed
        assert run.call_args.kwargs["workdir"] == "/proof"
        assert run.call_args.kwargs["mounts"][0].endswith("target=/proof,readonly")
        assert run.call_args.args[1][-1] == "Facts"

    def test_lean4_fail_when_cli_fails(self, tmp_path: Path) -> None:
        task = _fake_task()
        config = FormalVerificationConfig(enabled=True, properties=[self._lean4_prop("False")])
        with patch("bernstein.core.sandbox.isolated_process.run_isolated") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout=b"error: tactic 'decide' failed", stderr=b"")
            result = run_formal_verification(task, tmp_path, config)  # type: ignore[arg-type]
        assert result.passed is False
        assert len(result.violations) == 1
        assert result.violations[0].checker == "lean4"
        assert "tactic" in result.violations[0].counterexample

    def test_lean4_fails_closed_when_runtime_unavailable(self, tmp_path: Path) -> None:
        from bernstein.core.sandbox.isolated_process import IsolationUnavailable

        task = _fake_task()
        config = FormalVerificationConfig(enabled=True, properties=[self._lean4_prop()])
        with patch(
            "bernstein.core.sandbox.isolated_process.run_isolated", side_effect=IsolationUnavailable("lean not found")
        ):
            result = run_formal_verification(task, tmp_path, config)  # type: ignore[arg-type]
        assert result.passed is False
        assert result.properties_checked == 1

    def test_lean4_timeout_produces_violation(self, tmp_path: Path) -> None:
        import subprocess

        task = _fake_task()
        config = FormalVerificationConfig(enabled=True, properties=[self._lean4_prop()], timeout_s=1)
        with patch(
            "bernstein.core.sandbox.isolated_process.run_isolated", side_effect=subprocess.TimeoutExpired(["lean"], 1)
        ):
            result = run_formal_verification(task, tmp_path, config)  # type: ignore[arg-type]
        assert result.passed is False
        assert result.violations[0].counterexample == "(timeout)"


# ---------------------------------------------------------------------------
# load_formal_verification_config
# ---------------------------------------------------------------------------


class TestLoadFormalVerificationConfig:
    def test_returns_none_when_no_bernstein_yaml(self, tmp_path: Path) -> None:
        result = load_formal_verification_config(tmp_path)
        assert result is None

    def test_returns_none_when_no_formal_section(self, tmp_path: Path) -> None:
        (tmp_path / "bernstein.yaml").write_text("goal: test\n")
        result = load_formal_verification_config(tmp_path)
        assert result is None

    def test_parses_minimal_config(self, tmp_path: Path) -> None:
        (tmp_path / "bernstein.yaml").write_text(
            "goal: test\nformal_verification:\n  enabled: true\n  properties: []\n"
        )
        config = load_formal_verification_config(tmp_path)
        assert config is not None
        assert config.enabled is True
        assert config.properties == []

    def test_parses_properties(self, tmp_path: Path) -> None:
        yaml_content = """
goal: test
formal_verification:
  enabled: true
  block_on_violation: false
  timeout_s: 30
  properties:
    - name: output_non_empty
      invariant: "result_length > 0"
      checker: z3
    - name: lean_theorem
      invariant: "True"
      checker: lean4
      lemmas_file: proofs/lemmas.lean
"""
        (tmp_path / "bernstein.yaml").write_text(yaml_content)
        config = load_formal_verification_config(tmp_path)
        assert config is not None
        assert config.block_on_violation is False
        assert config.timeout_s == 30
        assert len(config.properties) == 2
        p0, p1 = config.properties
        assert p0.name == "output_non_empty"
        assert p0.invariant == "result_length > 0"
        assert p0.checker == "z3"
        assert p1.checker == "lean4"
        assert p1.lemmas_file == "proofs/lemmas.lean"

    def test_unknown_checker_defaults_to_z3(self, tmp_path: Path) -> None:
        yaml_content = """
goal: test
formal_verification:
  enabled: true
  properties:
    - name: p
      invariant: "True"
      checker: unknown_solver
"""
        (tmp_path / "bernstein.yaml").write_text(yaml_content)
        config = load_formal_verification_config(tmp_path)
        assert config is not None
        assert config.properties[0].checker == "z3"

    def test_invalid_yaml_returns_none(self, tmp_path: Path) -> None:
        (tmp_path / "bernstein.yaml").write_text("formal_verification: not-a-dict\n")
        # load_formal_verification_config logs a warning and returns None
        result = load_formal_verification_config(tmp_path)
        assert result is None


# ---------------------------------------------------------------------------
# seed.py integration
# ---------------------------------------------------------------------------


class TestSeedFormalVerificationParsing:
    def test_seed_parses_formal_verification(self, tmp_path: Path) -> None:
        from bernstein.core.seed import parse_seed

        yaml_content = """
goal: test goal
formal_verification:
  enabled: true
  block_on_violation: true
  timeout_s: 45
  properties:
    - name: has_output
      invariant: "result_length > 0"
      checker: z3
"""
        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text(yaml_content)
        seed = parse_seed(seed_file)
        assert seed.formal_verification is not None
        assert seed.formal_verification.enabled is True
        assert seed.formal_verification.timeout_s == 45
        assert len(seed.formal_verification.properties) == 1
        assert seed.formal_verification.properties[0].name == "has_output"

    def test_seed_formal_verification_absent_is_none(self, tmp_path: Path) -> None:
        from bernstein.core.seed import parse_seed

        (tmp_path / "bernstein.yaml").write_text("goal: minimal\n")
        seed = parse_seed(tmp_path / "bernstein.yaml")
        assert seed.formal_verification is None

    def test_seed_rejects_non_mapping(self, tmp_path: Path) -> None:
        from bernstein.core.seed import SeedError, parse_seed

        (tmp_path / "bernstein.yaml").write_text("goal: x\nformal_verification: bad_string\n")
        with pytest.raises(SeedError, match="formal_verification must be a mapping"):
            parse_seed(tmp_path / "bernstein.yaml")

    def test_seed_rejects_invalid_checker(self, tmp_path: Path) -> None:
        from bernstein.core.seed import SeedError, parse_seed

        yaml_content = """
goal: x
formal_verification:
  properties:
    - name: p
      invariant: "True"
      checker: bad_checker
"""
        (tmp_path / "bernstein.yaml").write_text(yaml_content)
        with pytest.raises(SeedError, match="checker must be 'z3' or 'lean4'"):
            parse_seed(tmp_path / "bernstein.yaml")

    def test_seed_rejects_non_bool_enabled(self, tmp_path: Path) -> None:
        from bernstein.core.seed import SeedError, parse_seed

        (tmp_path / "bernstein.yaml").write_text("goal: x\nformal_verification:\n  enabled: maybe\n")
        with pytest.raises(SeedError, match="enabled must be a bool"):
            parse_seed(tmp_path / "bernstein.yaml")
