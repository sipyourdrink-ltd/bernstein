## Replay includes tasks that finish during the final status check

The orchestrator now records verification results for tasks first seen
as done during the final status check. Interrupted verification gates
and non-conflict merge failures no longer count as successful completions.
`bernstein replay latest --verify`
prefers the full run over individual task checkpoints. With `--as-json`
it reports the selected run ID in a single JSON object.
