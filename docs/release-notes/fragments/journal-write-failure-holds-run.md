## A run stops starting agents when its journal cannot be written

A failed journal write used to leave only a warning: agents kept working, and
the shorter journal still verified. The run now starts no agent and accepts no
merge until writing works again, or until an operator creates
`.sdd/runtime/allow_journal_gaps`. Lost events are recorded in the journal, and
`bernstein replay <run_id> --verify` reports such a run as incomplete.
