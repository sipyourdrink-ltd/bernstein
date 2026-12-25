## An ACP permission answer is no longer lost while the approval queue is busy

When a client of `bernstein acp serve` answered a permission request while
another process kept the approval queue locked for more than 10 seconds, the
answer was dropped. The call was then denied, and the audit log said that nobody
had decided. The server now keeps trying to record the answer until the request
times out or its turn ends. As before, a call runs only once its approval is
recorded. An answer that could not be recorded is now reported in the server's
log.
