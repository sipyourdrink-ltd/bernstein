## Evolution sandbox tests no longer inherit the whole environment

**Behaviour change.** `bernstein evolve run` tests a proposal by running code the
proposal changed. Those tests used to get every variable of the calling process.
They now get the filtered environment of quality-gate commands, and names listed
under `quality_gates.env_passthrough` reach them too.

The sandbox is a separate git worktree. It does not stop the tests from reading
your user's files.
