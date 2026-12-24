## Requests to stop an agent are carried out

`POST /agents/{id}/kill` accepted a request, wrote a `.kill` file, and nothing
read it: the agent went on. A single-cell run now stops the agent at its next
tick, and the stopped agent's task can be given to a new agent.

This does not switch on any automatic stop. The behavior monitor records and
logs as before, and its stop is not carried out. The security incident
responder is not wired in, and budget stop requests are not covered by this
change. Multi-cell runs do not process these files yet.
