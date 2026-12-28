## A held audit log no longer stalls ACP permission requests

`bernstein acp serve` now keeps reading messages while a permission decision waits
to be recorded, so other sessions can still be cancelled. Before, another process
that held the audit log's lock could stall the whole server when a client answered
a permission request, or when nobody answered it in time. As before, a call runs
only once its approval is recorded. It is denied if that does not happen in time.
