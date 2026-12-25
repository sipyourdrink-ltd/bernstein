### `volunteer verify-bundle` no longer passes your environment to the checks

The checks of a bundle run the contributor's code. They now get the same minimal
environment as the run that produced the bundle instead of everything in your
shell. The code still runs on your machine as your user, and the command's help
says so.

A check that needs a tool outside `/usr/local/bin:/usr/bin:/bin`, or a variable
from your shell, now fails verification.
