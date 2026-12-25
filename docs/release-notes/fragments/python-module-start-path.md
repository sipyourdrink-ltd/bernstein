### Processes Bernstein starts no longer import from the project root

The task server, the spawner, the watchdog, the detached run supervisor and the
other Python processes that Bernstein starts for itself no longer put the
project root on the Python import path, so a file in the project cannot stand
in for an installed module.

If you relied on this, for example a `plugins:` entry in `bernstein.yaml` that
names a module kept in the project root (including `examples.plugins.*` in a
Bernstein source checkout), install the module or set `PYTHONPATH` to its
directory.
