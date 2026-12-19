## Retry subtask creation after a lost response

Send an optional `idempotency_key` to `POST /api/v1/tasks/self-create` to
commit the child and parent wait together in the primary task journal.
A retry with the same validated request returns the existing child, even
after restart. Requests without a key retain the previous behavior.
