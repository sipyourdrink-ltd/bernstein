## Aider receives a task's declared files and a custom OpenAI-compatible base URL

A task's `owned_files` and `context_files` now reach aider as `--file` and
`--read`, and an ignore file limits the chat and the repo map to that set.
They were dropped before the spawn, so aider mapped the whole tree. Tasks
without declared files start as before.

`OPENAI_API_BASE` and `OPENAI_BASE_URL` are passed to aider. With either one
set, a model name without a provider prefix is sent as `openai/<model>`.
Aider also no longer tries to fetch URLs that appear in the task prompt.
