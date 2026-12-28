## The A/B split stops the agent it replaces

When `ab_test` routed a task to the alternate model, the agent started first was
meant to be discarded. Instead the alternate agent ran on the same task without
the orchestrator tracking it, and the first one stayed in charge. The first agent
is now stopped and the alternate takes over the task. A resumed agent is no
longer replaced.
