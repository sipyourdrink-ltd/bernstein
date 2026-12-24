## Tool-call approvals from another process reach the waiting call

A tool call waiting for approval now picks up a decision made by another
process, such as `bernstein approve --tool`. The first published decision
stands, and a later timeout neither replaces it nor adds an audit record.
Requests from an ACP session are still decided only in that session.

An agent's requests are in its worktree, so pass `--workdir <agent worktree>`
to the command. The server still lists only requests in its own directory that
existed when it opened the queue.

Resolution files are signed with a key derived from the audit key. A file that
is unsigned, altered or made for another request is refused, and the refusal is
not recorded as a person's decision. Files written by earlier versions are
unsigned, so they load as rejections. If you moved the audit key, the waiting
call needs the same key as the process that decides, or it refuses the call.

A tool call that needs approval is refused when the approval queue is
unavailable, and a timeout denies it even while another process holds the
queue. An unusable request file is skipped and does not affect other requests.
The permission hook for Claude Code now has a timeout longer than
`approvals.timeout_seconds`, so the approval timeout takes effect first. The
longest `approvals.timeout_seconds` is now seven days.
