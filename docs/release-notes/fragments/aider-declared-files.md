## Aider receives a task's declared files and a custom OpenAI-compatible base URL

A task's `owned_files` and `context_files` now reach aider as `--file` and
`--read`. They were dropped before the spawn, so aider mapped the whole tree.
When `owned_files` is set, an ignore file also limits the chat and the repo
map to the declared files; without it, aider still maps the whole tree. A
context file that did not resolve, or a path outside the worktree, is not
passed.

Two changes apply to every aider task. `OPENAI_API_BASE` and
`OPENAI_BASE_URL` are passed to aider, and with either one set, a model name
without a provider prefix is sent as `openai/<model>`. Aider also no longer
tries to fetch URLs that appear in the task prompt.
