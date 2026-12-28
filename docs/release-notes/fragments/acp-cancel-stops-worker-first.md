## Cancelling an ACP turn stops its worker first

Cancelling a turn in `bernstein acp serve` now stops the worker before it records
the rejection of requests that are still open. The cancelled turn waits at most
15 seconds for that record. Meanwhile the server still reads other messages, such
as a cancel for another session. Before, another process that held the audit log's
lock could stall the server while the worker kept running.
