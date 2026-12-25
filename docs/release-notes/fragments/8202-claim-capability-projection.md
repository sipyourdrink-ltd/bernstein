## Claim receipts honour a task's declared capabilities

`POST /tasks/claim-receipt` with a `capability` filter now evaluates the
capabilities a task declares in `requires`. Before this change, the TaskStore
projection dropped that field, so a capability-scoped filter refused every
TaskStore-backed task. The signed receipt's `backlogSnapshot` carries the
projected `capabilities` for offline reprojection (#8202).
