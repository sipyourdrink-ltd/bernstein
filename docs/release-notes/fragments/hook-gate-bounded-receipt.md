## The in-process verification gate waits a limited time for its receipt

`bernstein hook-gate check` now waits at most 15 seconds to store the receipt of
a decision. The decision applies either way. When no receipt was stored, the
entry in the session's hook log has an empty `receipt_task_id`.
