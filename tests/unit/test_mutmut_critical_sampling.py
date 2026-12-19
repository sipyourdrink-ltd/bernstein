"""The journal's fixed mutation sample should reach code throughout the module."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from scripts import mutmut_critical as gate


def _mutants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, limit: int) -> list[str]:
    """Observe each temporary edit through the same entry point the gate uses."""
    target = tmp_path / "sample.py"
    target.write_text(source)
    seen: list[str] = []

    def observe(_tests: tuple[str, ...], timeout: int) -> bool:
        seen.append(target.read_text())
        return True

    module = next(mod for mod in gate.MODULES if mod.key == "journal_verify")
    monkeypatch.setattr(gate, "REPO", tmp_path)
    monkeypatch.setattr(gate, "_run_tests", observe)
    result = gate._mutate_module(replace(module, source=target.name, max_candidates=limit), verbose=False)
    assert seen[0] == target.read_text() == source
    assert len(seen) - 1 == result.total == len(result.survivors)
    return seen[1:]


def test_prose_is_untouched_but_embedded_expressions_still_mutate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (
        '"""True or False and not 0."""\n'
        "def status(left, right):\n"
        '    """Return a word or a value."""\n'
        "    if left and right:  # not prose and not code\n"
        '        raise ValueError("choose one or the other")\n'
        '    return f"left or right: {left or right}"\n'
    )
    assert _mutants(tmp_path, monkeypatch, source, 20) == [
        source.replace("if left and right", "if left or right"),
        source.replace("{left or right}", "{left and right}"),
    ]


def test_each_change_is_distinct_and_compiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = (
        "def check(a, b, c):\n"
        "    mode = 0o755\n"
        "    mask = 0x400\n"
        "    if a and b and c:\n"
        "        return True\n"
        "    return len([]) == 0\n"
    )
    mutants = _mutants(tmp_path, monkeypatch, source, 20)
    assert len(mutants) == len(set(mutants))
    for mutant in mutants:
        compile(mutant, "sample.py", "exec")
    assert any("a or b and c" in mutant for mutant in mutants)
    assert any("a and b or c" in mutant for mutant in mutants)
    assert any("return False" in mutant for mutant in mutants)
    assert any("0 * len([])" in mutant for mutant in mutants)
    assert any("len([None])" in mutant for mutant in mutants)
    assert any("len([]) == 1" in mutant for mutant in mutants)


def test_bounded_sample_covers_the_file_reproducibly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = "".join(f"enabled_{n} = True\n" for n in range(100))
    mutants = _mutants(tmp_path, monkeypatch, source, 5)
    assert mutants == _mutants(tmp_path, monkeypatch, source, 5)
    assert len(mutants) == 5
    changed = [n for mutant in mutants for n, row in enumerate(mutant.splitlines()) if "False" in row]
    assert len(changed) == len(mutants)
    assert changed[0] == 0 and changed[-1] == 99
    assert any(40 <= n < 60 for n in changed)
    assert len(_mutants(tmp_path, monkeypatch, source, 1)) == 1
    assert _mutants(tmp_path, monkeypatch, source, 0) == []
