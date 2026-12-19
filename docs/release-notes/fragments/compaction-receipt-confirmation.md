## Confirm proactive compaction before recording savings

A successful HTTP response alone no longer generates a proactive
compaction receipt or savings metric. Bernstein checks the returned task
ID and description. The pressure message now reports observed usage even
when the server leaves the description unchanged.
