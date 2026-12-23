## Record late adapter refusals in the model-call ledger

When a local adapter reports an abort after returning its process handle,
the ledger now records a failed call even when the process exits zero.
This applies to fresh and resumed sessions. A success marker cannot
override a missing in-process result or a pending outcome check.
Letta memory export can finish separately without failing a clean call.
