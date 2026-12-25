### AI CLIs used for planning, judging and review no longer run in the project

When the internal, judge or review provider is a CLI, it now starts in an empty
temporary directory, with a filtered environment, and as far as the CLI allows
with no tools and no auto-approval. Project settings, instruction files and
`.env` files in the project are no longer picked up by these calls.

- `claude` also gets `@path` file mentions turned off. This needs CLI 2.1.299:
  older versions still expand them, and before 2.1.257 also for files outside
  the working directories, which include any your own settings add.
- A variable your CLI needs that is not passed (for example the key of a custom
  provider) can be named in `BERNSTEIN_ALLOWED_API_KEY_ENVS`.
- `qwen` is no longer started with `-y`, and `codex` is started as `codex exec`.
- A CLI too old for one of the new options exits with an error, and so may one
  that is missing a variable. Check the log: the cross-model verifier counts a
  failed review call as `approve`, and the judge answers `retry` and flags the
  task.
- Not every CLI can switch everything off: `codex` still starts the MCP servers
  of your own `config.toml`, `gemini` your own hooks, extensions and MCP
  servers, and `goose` is only set to chat mode.
