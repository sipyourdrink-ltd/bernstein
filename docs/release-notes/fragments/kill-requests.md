## Requests to stop an agent are carried out

`POST /agents/{id}/kill`, the real-time behavior monitor and the security
incident responder write a `.kill` file, and the orchestrator did not read it:
the request was accepted and the agent went on. A single-cell run now stops the
agent at its next tick.

This also turns on the behavior monitor's automatic stop. An agent whose
progress report names a command or file the monitor treats as dangerous is now
stopped, not only logged. A stopped agent's task can be given to a new agent.
Multi-cell runs do not process these files yet.
