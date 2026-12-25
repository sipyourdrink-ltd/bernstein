## Role templates and AI CLI settings are protected files

Agent changes to the prompts that Bernstein loads from a project
(`templates/roles/`, `templates/skills/`, `templates/prompts/` and
`templates/mode_profiles/`) now wait for a person in every approval mode. So do
changes to the settings, hooks and plugins of the supported AI CLIs, such as
`.claude/settings.json`, `.claude/hooks/` and `.codex/config.toml`. The rest of
`templates/` is not affected.

A shell command in a project's own role template now runs only in a workspace
where you ran `bernstein trust`. Elsewhere it stays in the prompt as text and
the log says so. Templates that ship with Bernstein are not affected.
