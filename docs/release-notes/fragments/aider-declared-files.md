## Aider opens a task's declared files

A task's `owned_files` now reach aider as `--file`, so aider can edit them
without asking. Only relative paths to single files that resolve inside the
worktree and outside `.git` are passed. A file that does not exist yet is
created, empty, even if the model writes nothing into it. Globs, directories and anything else are left out, as before. A task
without declared files runs with the same command line as before. Container,
sandbox, runtime-bridge and in-process spawns do not forward the list.
