## The `llm_review` check no longer loads configuration from the reviewed tree

The `llm_review` completion check runs the `claude` CLI on the host, in the tree
under review. It now loads only the operator's user settings: project settings,
hooks, `CLAUDE.md` and `AGENTS.md` files and MCP servers from that tree do not
apply, and the reviewer can only read and search files. With `claude` CLI 2.1.257
or later it reads only that tree, the directories the operator has added and the
CLI's own files. The operator's own hooks and the CLI's auto memory are off during
the review. A `claude` CLI that lacks the required flags, or that exits with an
error, fails the check and the reason is reported.
