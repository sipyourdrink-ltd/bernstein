## Claim receipts honour a task's declared tags

`POST /tasks/claim-receipt` now evaluates the tags a task declares. Before this
change, the TaskStore projection dropped that field, so a claim filter with an
`admits` predicate could not refuse a tagged TaskStore-backed task. The signed
receipt's `backlogSnapshot` carries the projected `tags` for offline
reprojection (#8373).
