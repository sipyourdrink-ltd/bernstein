## An agent with several tasks finishes all of them

An agent given more than one task was stopped, and its branch merged, as soon
as the first one was reported done. The other tasks were then retried or failed,
and unfinished commits for them could be merged unverified. A reported task now
waits until the agent holds no other task, or has exited or timed out. It then
goes through the same checks and approval before anything is merged; files the
agent had not committed are kept on a salvage ref. A task such an agent left
unfinished is retried or failed without being completed from what it left
behind. Tasks that are reported done together share one branch, so it is merged
only if all of them pass their checks and approval; if one is refused, the
others are sent back with it. If a waiting task is closed, reopened or failed by hand after its agent
has ended, that agent's work is not merged; it is kept on a salvage ref. At the
end of a run a waiting task is processed even if its agent is still working, so
what that agent has committed by then is merged with it. One case is unchanged:
if an agent ends before the orchestrator has seen its first task reported done,
nothing waits for that task, and files the agent had not committed can still be
merged unverified.
