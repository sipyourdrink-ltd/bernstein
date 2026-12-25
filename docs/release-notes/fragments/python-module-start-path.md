### Processes Bernstein starts no longer import from the project root

The Python processes that Bernstein starts for itself on your machine (task
server, spawner, watchdog, run supervisor, agent wrappers and the others) and
the MCP server entries it writes now use `-P`, so a file in the project cannot
stand in for an installed module. An older entry in `.claude/mcp.json` gets the
new `args` on the next run; its `command`, `env` and other keys stay. For an
entry added with `bernstein desktop-register`, run that command again. If a
team shares `.claude/mcp.json` and runs different versions, each version
changes the `args` back to its own.

If you kept a `plugins:` module in the project root, it no longer imports.
Install it, or put it in a folder that holds only the plugin and name that
folder in `PYTHONPATH`; do not name the project root. A plugin that has already
failed to load stays quarantined until you run
`bernstein quarantine re-enable DECLARATION_ID` (`bernstein doctor --json`
shows the ID). `examples.*` is not part of the installed package.
