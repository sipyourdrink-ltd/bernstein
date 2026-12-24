## Cancelling an ACP turn stops its worker first

Cancelling a turn in `bernstein acp serve` now stops the worker before it records
the rejection of requests that are still open. It waits at most 15 seconds for
that record, and the server keeps running meanwhile. Before, another process that
held the audit log's lock could stall the server while the worker kept running.
