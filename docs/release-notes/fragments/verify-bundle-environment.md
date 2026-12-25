### `volunteer verify-bundle` no longer passes your environment to the checks

The checks of a bundle run the contributor's code. They now get the same minimal
environment as the run that produced the bundle instead of everything in your
shell. The code still runs on your machine as your user, and the command's help
says so.

A check whose program is outside `/usr/local/bin:/usr/bin:/bin` is now refused
with `gate_not_executable`, and a check that needs a variable from your shell
now fails.
