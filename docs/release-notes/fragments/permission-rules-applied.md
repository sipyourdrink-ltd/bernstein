## `permission_rules:` deny and ask rules now stop tool calls

The rules in `.bernstein/rules.yaml` were parsed but never applied. They are now
applied to Claude Code agents, as written in every permission mode and at every
severity. A command pattern is checked against each chained command; this is a
guard against mistakes, not a sandbox. A run refuses to start when the rules cannot be
read, or when a `deny` or `ask` rule is configured with another adapter. A spawn
is refused, failing its task, when a `deny` or `ask` rule meets another adapter
picked by routing or failover, a container, a sandbox or a runtime bridge. An
`ask` rule refuses the call while approvals are off.
