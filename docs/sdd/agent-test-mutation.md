# Agent test mutation evidence

The opt-in [quality gate](../architecture/quality-pipeline.md) checks mock
calls before its existing mutation run. The check in `mock_spec.py` parses
Python source without importing test modules.

- The runner compares the worktree with the merge base of its configured
  ref and HEAD. Direct callers without a base compare pending edits with HEAD,
  or the last commit with its parent on a clean tree. The gate skips its
  file-content cache because identical source can have a different base.
- Git supplies the base blob for each changed test, including detected
  renames. The scanner compares occurrences of each call expression within
  the file, ignoring formatting and line numbers. A second identical call
  counts as an addition. A pure rename or confirmed deletion adds nothing.
  New files and caller-supplied tests Git identifies as untracked have no
  earlier calls.
- A missing base, unreadable blob, invalid source, unconfirmed missing file,
  symlink or path outside the worktree yields `inconclusive` with reason
  `evidence-missing`. The check reports no score and runs no mutant.
- With complete evidence, a finding fails the gate. Otherwise the existing
  mutation target selection, score threshold and tool checks still apply.

The scanner covers `test_*.py` and `*_test.py`. It recognizes direct imports
from `unittest.mock` and `mock`, import aliases and simple assignments.
First-party patch targets start with a public module or regular package
under the repository root or `src/`. Third-party targets, `patch.object`,
`patch.multiple`, dynamic targets, unpacked arguments and `conftest.py` are
outside this check. The scanner cannot verify the runtime value of a
variable passed as a spec.

Constructors such as `MagicMock(spec=False)` restrict attributes to those of
the supplied object. For `patch`, `False` disables the `spec`, `spec_set` or
`autospec` flag. A `None` spec leaves either kind of mock unrestricted.
`DEFAULT` has special meaning in the replacement slot of `patch` (`new=` or
the second positional argument). There it requests the usual mock.
