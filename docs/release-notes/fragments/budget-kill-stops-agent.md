## An agent over its token budget is stopped

The per-task token budget check marked the agent dead and wrote a `.kill` file
that nothing read, so the agent kept running while its task could be given to
another one. The check now stops the agent.
