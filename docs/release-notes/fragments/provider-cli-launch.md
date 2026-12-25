### AI CLIs used for planning, judging and review no longer run in the project

When the internal, judge or review provider is a CLI, it now starts in an empty
temporary directory, with a filtered environment, and as far as the CLI allows
with no tools and no auto-approval. Project settings, instruction files and
`.env` files are not read by these calls.

- A variable your CLI needs that is not passed (for example the key of a custom
  provider) can be named in `BERNSTEIN_ALLOWED_API_KEY_ENVS`.
- `qwen` is no longer started with `-y`, and `codex` is started as `codex exec`.
- A CLI too old for one of the new options fails with its own error message.
- Not every CLI can switch everything off: `codex` still starts the MCP servers
  of your own `config.toml`, and `goose` is only set to chat mode.
