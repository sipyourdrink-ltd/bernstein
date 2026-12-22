## Aider opens a task's declared files

A task's existing `owned_files` now reach aider as `--file`, so aider can edit
them without asking. Only relative paths to files that resolve inside the
worktree and outside `.git` are passed. Globs, directories, hard-linked files, files
that do not exist yet and anything else are left out, as before. A task with nothing to
pass runs with the same command line as before. Container, sandbox,
runtime-bridge and in-process spawns do not forward the list.
