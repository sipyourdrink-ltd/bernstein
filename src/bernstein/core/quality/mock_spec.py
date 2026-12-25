"""Find mocks in agent-written tests that do not name what they stand for (#6150).

A bare ``MagicMock()`` answers to any attribute name, so a test can configure
``mock.non_existent_method_xyz.return_value = 100``, assert it back, and pass
without touching the code it claims to test. The ``tests`` gate cannot see
this: a test ran and passed, which is all it measures.

Detecting the bad assertion after the fact would catch some shapes and miss
others. Requiring a spec makes the failure impossible at run time instead:
``create_autospec(PaymentService)``, ``MagicMock(spec=PaymentService)`` or
``patch("pkg.mod.Name", autospec=True)`` raise ``AttributeError`` on an
attribute the real object does not have. So the rule this module checks is
narrow and mechanical:

* a ``Mock`` / ``MagicMock`` / ``AsyncMock`` / ``NonCallableMock`` /
  ``NonCallableMagicMock`` call must pass a spec (the first positional
  argument, ``spec=`` or ``spec_set=``);
* a ``patch(...)`` whose target string names a first-party module must pass
  ``autospec=``, ``spec=``, ``spec_set=``, ``new=`` or ``new_callable=``, or
  give the replacement as its second positional argument.

A spec has to bind something: ``spec=None``, ``autospec=False`` and
``new=DEFAULT`` are what the call means with the keyword left out, so they do
not count. Names imported from ``unittest.mock`` or ``mock`` are resolved first,
so ``from unittest.mock import MagicMock as M`` is still ``MagicMock``.

Not checked, on purpose: third-party patch targets (``patch("requests.get")``)
are not code the change can make up; ``patch.object`` and ``patch.multiple``
name their target by object, and a non-literal target (``patch(f"{MOD}.f")``)
has no text to read, so this static pass cannot resolve them; ``conftest.py`` is
not a test module by :func:`is_test_file`.

Compare the call expressions with the original Git blobs. An unrelated
assertion edit leaves an old mock alone, even on the same line. Removing
the only spec from a multiline call changes its expression even when the
diff adds no lines. No test module is imported or executed.
"""

from __future__ import annotations

import ast
import os
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

#: Constructors that build a mock answering to any attribute unless given a spec.
MOCK_CONSTRUCTORS = frozenset({"Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock"})

#: Keywords that bound what a mock constructor answers to.
_CONSTRUCTOR_SPEC_KWARGS = frozenset({"spec", "spec_set"})

#: Keywords that make ``patch`` install something other than a spec-less ``MagicMock``.
_PATCH_SPEC_KWARGS = frozenset({"autospec", "spec", "spec_set", "new_callable"})

#: The modules a mock can be imported from.
_MOCK_MODULES = frozenset({"unittest.mock", "mock"})

#: Finding line prefix. The gate-evasion suite matches on it, so it is part of
#: the gate's output contract.
FINDING_TEXT = "mock without a spec"


@dataclass(frozen=True)
class UnspeccedMock:
    """One mock that answers to any attribute name.

    Attributes:
        path: Test file path as the caller named it.
        line: 1-based line of the call.
        call: The callee as written, e.g. ``MagicMock`` or ``mock.patch``.
        target: The ``patch`` target string, or ``""`` for a constructor.
    """

    path: str
    line: int
    call: str
    target: str = ""

    def render(self) -> str:
        """Return the finding as one ``path:line: ...`` line."""
        what = f'{self.call}("{self.target}")' if self.target else f"{self.call}()"
        remedy = "pass autospec=True" if self.target else "pass spec= or spec_set=, or build it with create_autospec()"
        return f"{self.path}:{self.line}: {FINDING_TEXT}: {what}; {remedy}"


def _callee_name(func: ast.expr) -> str:
    """Return ``func`` as dotted text (``MagicMock``, ``mock.patch``), or ``""``."""
    parts: list[str] = []
    node = func
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    parts.append(node.id)
    return ".".join(reversed(parts))


def _has_star_kwargs(call: ast.Call) -> bool:
    # ``MagicMock(**opts)`` may carry a spec this pass cannot see.
    return any(kw.arg is None for kw in call.keywords) or any(isinstance(a, ast.Starred) for a in call.args)


def _is_first_party(target: str, first_party: frozenset[str]) -> bool:
    return target.split(".", 1)[0] in first_party


def _supplies_spec(value: ast.expr, *, patch: bool = False) -> bool:
    """Constructors use False as a spec object. Only patch treats it as a disabled flag."""
    if not isinstance(value, ast.Constant):
        return True
    return value.value is not None and (not patch or value.value is not False)


def _constructor_is_unspecced(call: ast.Call) -> bool:
    if call.args and _supplies_spec(call.args[0]):
        return False
    return not any(kw.arg in _CONSTRUCTOR_SPEC_KWARGS and _supplies_spec(kw.value) for kw in call.keywords)


def _patch_target(call: ast.Call, first_party: frozenset[str], aliases: dict[str, str]) -> str | None:
    """The first-party target of a ``patch`` that installs a spec-less mock, else None."""
    if not call.args or not isinstance(call.args[0], ast.Constant) or not isinstance(call.args[0].value, str):
        return None
    target = call.args[0].value
    # An explicit replacement may itself be None or False. Only DEFAULT
    # tells patch to create its usual unspecced mock.
    replacement = (
        call.args[1] if len(call.args) > 1 else next((kw.value for kw in call.keywords if kw.arg == "new"), None)
    )
    name = _callee_name(replacement) if replacement is not None else ""
    replaced = replacement is not None and aliases.get(name, name.rsplit(".", 1)[-1]) != "DEFAULT"
    has_spec = any(kw.arg in _PATCH_SPEC_KWARGS and _supplies_spec(kw.value, patch=True) for kw in call.keywords)
    if replaced or has_spec or not _is_first_party(target, first_party):
        return None
    return target


def _calls(source: str, path: str, first_party: frozenset[str]) -> list[tuple[str, UnspeccedMock]]:
    """Pair each finding with its call expression, ignoring positions and formatting."""
    tree = ast.parse(source, filename=path)
    findings: list[tuple[str, UnspeccedMock]] = []

    def visit(node: ast.AST, aliases: dict[str, str]) -> None:
        # Local aliases must not reclassify another test's helper of the same name.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            aliases = aliases.copy()
        if isinstance(node, ast.ImportFrom) and not node.level and node.module in _MOCK_MODULES:
            aliases.update({alias.asname: alias.name for alias in node.names if alias.asname})
        elif isinstance(node, ast.arg):
            aliases.pop(node.arg, None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            aliases.pop(node.id, None)
        elif isinstance(node, ast.Call) and not _has_star_kwargs(node):
            callee = _callee_name(node.func)
            leaf = aliases.get(callee, callee.rsplit(".", 1)[-1])
            if leaf in MOCK_CONSTRUCTORS and _constructor_is_unspecced(node):
                findings.append((ast.dump(node), UnspeccedMock(path, node.lineno, callee)))
            elif leaf == "patch":
                target = _patch_target(node, first_party, aliases)
                if target is not None:
                    findings.append((ast.dump(node), UnspeccedMock(path, node.lineno, callee, target)))
        for child in ast.iter_child_nodes(node):
            visit(child, aliases)
        if isinstance(node, ast.Assign):
            value = _callee_name(node.value)
            leaf = aliases.get(value, value.rsplit(".", 1)[-1])
            if leaf in MOCK_CONSTRUCTORS or leaf in {"patch", "DEFAULT"}:
                aliases.update({target.id: leaf for target in node.targets if isinstance(target, ast.Name)})

    visit(tree, {})
    return sorted(findings, key=lambda item: (item[1].line, item[1].call))


def find_unspecced_mocks(
    source: str,
    path: str,
    first_party: frozenset[str] = frozenset(),
    *,
    previous: str = "",
) -> list[UnspeccedMock]:
    """Return new or changed mock calls compared with a known earlier source.

    A new file has an empty predecessor. Matching occurrences individually
    keeps a second identical call visible. Prefer exact line matches when
    multiple calls have the same AST, including a new call above an old one.
    """
    old = _calls(previous, path, first_party)
    current = _calls(source, path, first_party)
    old_lines, lines = previous.splitlines(), source.splitlines()
    remaining = Counter(key for key, _ in old)
    exact = Counter((key, old_lines[f.line - 1]) for key, f in old)
    changed: list[tuple[str, UnspeccedMock]] = []
    for key, finding in current:
        pair = (key, lines[finding.line - 1])
        if exact[pair]:
            exact[pair] -= 1
            remaining[key] -= 1
        else:
            changed.append((key, finding))
    results: list[UnspeccedMock] = []
    for key, finding in changed:
        if remaining[key]:
            remaining[key] -= 1
        else:
            results.append(finding)
    return results


def first_party_names(run_dir: Path) -> frozenset[str]:
    """Return the top-level importable names the project at ``run_dir`` owns.

    Packages and modules directly under ``src/`` (the src layout) and at the
    repository root count. ``tests`` and private names do not.
    """
    names: set[str] = set()
    for base in (run_dir / "src", run_dir):
        if base.is_symlink() or not base.is_dir():
            continue
        for entry in base.iterdir():
            stem = entry.stem if entry.suffix == ".py" else entry.name
            if entry.is_symlink() or stem.startswith(("_", ".")) or stem in {"tests", "test", "src"}:
                continue
            if (entry.is_dir() and (entry / "__init__.py").is_file()) or (entry.is_file() and entry.suffix == ".py"):
                names.add(stem)
    return frozenset(names)


def is_test_file(path: str) -> bool:
    """Return whether ``path`` names a pytest test module."""
    name = Path(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--literal-pathspecs", *args], cwd=root, check=True, capture_output=True, timeout=30
    ).stdout


def _test_blobs(root: Path, paths: set[str], base_ref: str | None) -> dict[str, str | None]:
    """Map changed test paths to their base blobs, or None for proven additions."""
    if _git(root, "rev-parse", "--show-prefix").strip():
        raise ValueError("run directory is not the worktree root")
    untracked: set[str] = set()
    if paths:
        untracked = {
            os.fsdecode(p) for p in _git(root, "ls-files", "--others", "-z", "--", *sorted(paths)).split(b"\0") if p
        }
    # The runner knows the task's base. Direct callers without a base use
    # pending edits against HEAD, or the last commit on a clean worktree.
    base = _git(root, "merge-base", "--", base_ref, "HEAD").decode().strip() if base_ref else "HEAD"
    flags = ("diff", "--no-ext-diff", "--no-textconv", "--find-renames", "--raw", "--no-abbrev", "-z")
    diff = _git(root, *flags, base, "--")
    if not base_ref and not diff and not untracked:
        diff = _git(root, *flags, "HEAD^", "--")
    blobs: dict[str, str | None] = {}
    deleted: set[str] = set()
    # NUL delimiters preserve spaces, quoted names and non-ASCII paths.
    records = iter(diff.rstrip(b"\0").split(b"\0")) if diff else iter(())
    for header in records:
        old_mode, _, blob, _, status = header.split()
        path = os.fsdecode(next(records))
        if status.startswith((b"R", b"C")):
            if status.startswith(b"R"):
                deleted.add(path)
            path = os.fsdecode(next(records))
        if status == b"D" and path not in untracked:
            deleted.add(path)
        elif is_test_file(path):
            if status == b"A":
                blobs[path] = None
            elif status.startswith((b"M", b"R", b"C", b"D")) and old_mode.startswith(b":100"):
                blobs[path] = blob.decode("ascii")
            else:
                raise ValueError(f"cannot establish the previous test source for {path}")
    for path in untracked:
        if is_test_file(path):
            blobs.setdefault(path, None)
    for path in paths - deleted - blobs.keys():
        if not (root / path).is_file():
            raise ValueError(f"missing test path {path}")
    return blobs


def scan_test_files(run_dir: Path, test_files: Iterable[str], base_ref: str | None = None) -> list[UnspeccedMock]:
    """Compare test calls with Git evidence, refusing unverified paths or history."""
    root = run_dir.resolve(strict=True)
    paths: set[str] = set()
    for name in test_files:
        if not is_test_file(name):
            continue
        path = root / name
        if not path.is_relative_to(root) or ".." in path.parts or path.resolve() != path:
            raise ValueError(f"test path outside the worktree or through a symlink: {name}")
        paths.add(path.relative_to(root).as_posix())
    blobs = _test_blobs(root, paths, base_ref)
    first_party = first_party_names(root)
    findings: list[UnspeccedMock] = []
    for rel, blob in sorted(blobs.items()):
        path = root / rel
        if not path.is_relative_to(root) or path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f"expected a regular test file inside the worktree: {rel}")
        previous = _git(root, "cat-file", "blob", blob).decode("utf-8") if blob else ""
        source = path.read_text(encoding="utf-8")
        findings.extend(find_unspecced_mocks(source, rel, first_party, previous=previous))
    return findings
