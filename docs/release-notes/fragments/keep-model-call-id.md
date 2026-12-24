## Traces keep the id of their model call

A generated model-call id is 16 hexadecimal characters. When all of them were
digits and passed the card-number checksum, the trace stored `[REDACTED]`
instead, so it no longer pointed to its entry in the model-call ledger. Traces
now keep a generated id, as they already did for their own `trace_id`. Any other
value in that field still goes through the redactor.
