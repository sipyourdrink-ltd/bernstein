## Confirm proactive compaction before recording savings

A successful HTTP response alone no longer generates a proactive
compaction receipt or savings metric. Bernstein checks the returned task
ID and description, and skips the update if the final validated text
saves no estimated tokens. Logging a confirmed update no longer implies
that the audit chain accepted a receipt.
