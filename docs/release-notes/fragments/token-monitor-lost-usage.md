## Live token totals keep usage read between two samples

The token monitor reads each agent's usage file on every tick but stored the
total only when it took a growth sample, at most once every 30 seconds. When an
agent wrote usage again within those 30 seconds, the later record was dropped
from the next total. The total now keeps every record it reads, so the stop for
an agent that reaches 50,000 tokens without changing a file can act earlier for
agents that report usage often.

A line that the agent is still writing is now read again once it is complete,
and a record of the wrong shape no longer drops the records read with it.
