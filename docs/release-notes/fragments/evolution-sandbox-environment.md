## Evolution tests no longer inherit the whole environment

**Behaviour change.** `bernstein evolve run` tests a proposal by running code the
proposal changed. Those tests used to get every variable of the calling process.
They now get the filtered environment of quality-gate commands, and names listed
under `quality_gates.env_passthrough` reach them too.

A test command that exits with an error is now a failed validation. Before, a
suite that stopped without reporting a failed test could count as passed, and
the proposal could be applied. The sandbox runs `scripts/run_tests.py`, so in a
project without that script `evolve run` no longer applies any proposal.

An orchestrator in evolve mode starts the project's tests and linter with the
same filtered environment and the same `quality_gates.env_passthrough`. **If the
tests need a variable that is not listed, they fail and evolve mode stops
committing.** The warning names up to six withheld variables. The cycle's changes
stay staged. An uncommitted edit to a tracked `bernstein.yaml` is reverted when
these tests fail, as before: commit the edit when you add a name, then restart the
run.

The sandbox is a separate git worktree. It does not stop the tests from reading
your user's files.
