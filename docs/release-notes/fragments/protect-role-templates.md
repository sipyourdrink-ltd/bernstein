## Role templates and AI CLI settings are protected files

Agent changes to the prompts that Bernstein loads from a project
(`templates/roles/`, `templates/skills/`, `templates/prompts/` and
`templates/mode_profiles/`) now wait for a person in every approval mode. So do
changes to the settings, hooks and plugins of Claude Code, Codex, Gemini CLI,
Qwen Code, Cursor, OpenCode, Kilo, Kiro, Amp, Auggie, Droid, Pi and Aider, such
as `.claude/settings.json`, `.claude/hooks/` and `.codex/config.toml`. The rest
of `templates/` is not affected. If your project keeps files of its own in one of
these four directories, for example web pages in `templates/roles/`, changes to
them wait as well. Changes to `.cursor/mcp.json` do not wait.

A shell command in a project's own role template now runs only in a workspace
where you ran `bernstein trust`. Elsewhere it stays in the prompt as text and
the log says so. Templates that ship with Bernstein are not affected.
