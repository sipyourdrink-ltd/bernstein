## The rovo adapter runs Rovo CLI

The `rovo` adapter now starts Atlassian's Rovo CLI as `rovo run`. It used to
run only `acli rovodev run`, which failed with "command not found" on a machine
that has Rovo CLI but not the Atlassian CLI. When only `acli` is installed, the
adapter still runs Rovo Dev CLI through `acli rovodev run`.
