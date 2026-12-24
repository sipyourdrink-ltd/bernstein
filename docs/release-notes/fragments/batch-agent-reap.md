## An agent with several tasks finishes all of them

An agent given more than one task was stopped, and its branch merged, as soon
as the first one was reported done. The other tasks were then retried or failed,
and unfinished commits for them could be merged unverified. A reported task now
waits until the agent holds no other task, or has exited or timed out.
