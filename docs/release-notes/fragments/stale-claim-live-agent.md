## A task that runs longer than 15 minutes keeps its claim

The stale-claim check failed a claimed task after 15 minutes even when its agent
was alive and had a budget of 30 minutes or more, and it recorded that there was
no live agent. The timeout now counts from the end of the agent's own runtime
budget, and the recorded reason names the agent and that budget.
