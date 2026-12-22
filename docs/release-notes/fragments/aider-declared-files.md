## Aider receives a task's declared files and a custom OpenAI-compatible base URL

A task's `owned_files` and `context_files` now reach aider as `--file` and
`--read`. They were dropped before the spawn, so aider mapped the whole tree.
A context file inside the owned scope is passed as `--file`, so it stays
editable. Directories and globs, including character classes such as
`test_[12].py`, are allowed but not opened up front.

When `owned_files` is set, an ignore file also limits the chat and the repo
map to the declared files, and aider does not fetch URLs from the task prompt.
Without `owned_files`, both stay as before.

The exclusions in the repository's `.aiderignore` still apply. Its `!` lines
are not applied while `owned_files` is set. A context file that did not
resolve, a path outside the worktree and an excluded file are not passed.

`OPENAI_API_BASE` and `OPENAI_BASE_URL` now reach aider. `OPENAI_API_BASE`
wins when both are set, and both carry that one URL. The admission policy
judges it before the launch, on first spawn and on resume. A model name
without a provider prefix is sent as `openai/<model>`.
