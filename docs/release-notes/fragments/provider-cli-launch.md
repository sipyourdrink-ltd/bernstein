### AI CLIs used for planning, judging and review no longer run in the project

When the internal, judge or review provider is a CLI, it now starts in an empty
temporary directory, with a filtered environment, no auto-approval and as few
tools as the CLI has options to leave. Project settings, instruction files and
`.env` files in the project are no longer picked up by these calls.

- `claude` also gets `@path` file mentions turned off. This needs CLI 2.1.299:
  older versions still expand them, and before 2.1.257 also for files outside
  the working directories, which include any your own settings add.
- The common sign-in, endpoint, proxy and certificate variables are passed, not
  every variable a CLI knows. One your CLI needs that is not passed (for example
  the key of a custom provider) can be named in `BERNSTEIN_ALLOWED_API_KEY_ENVS`.
- `qwen` is no longer started with `-y`, and `codex` is started as `codex exec`.
- A CLI too old for one of the new options exits with an error, and so may one
  that is missing a variable. Check the log: the cross-model verifier counts a
  failed review call as `approve`, and the judge answers `retry` and flags the
  task.
- `codex` fails on a feature name it does not know, so a version that lacks or
  drops one of the names Bernstein disables fails every call.
- Not every CLI can switch everything off: `codex` still offers `apply_patch`
  (in a read-only sandbox), `tool_search`, `request_user_input` and goals, and
  starts the MCP servers of your own `config.toml`; `gemini` still starts your own hooks, extensions and MCP
  servers, and `goose` is only set to chat mode.
