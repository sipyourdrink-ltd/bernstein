### Processes Bernstein starts no longer import from the project root

The Python processes that Bernstein starts for itself on your machine (task
server, spawner, watchdog, run supervisor, agent wrappers and the others) and
the MCP server entries it writes now use `-P`, so a file in the project cannot
stand in for an installed module. An older `bernstein` entry in
`.claude/mcp.json` gets the new `args` on the next run. Its `command` stays
only if the `args` were the ones Bernstein wrote; otherwise it is replaced
too, as before. `env` and other keys stay. An entry that names a server by
`url` is now left as it is. For an entry added with
`bernstein desktop-register`, run that command again; it replaces a `url`
entry with a command and keeps `env`. If a team shares `.claude/mcp.json` and
runs different versions, each version rewrites the entry in its own form.
`bernstein stop` still removes the whole `bernstein` entry, as before.

If you kept a `plugins:` module in the project root, it no longer imports.
Install it, or put it in a folder that holds only the plugin and name that
folder in `PYTHONPATH`; do not name the project root. A plugin that has already
failed to load stays quarantined until you run
`bernstein quarantine re-enable DECLARATION_ID` (`bernstein doctor --json`
shows the ID). `examples.*` is not part of the installed package.
