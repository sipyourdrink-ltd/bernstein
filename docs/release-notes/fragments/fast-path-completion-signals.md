## Tasks with declared completion signals are not completed by the fast path

The fast path runs a formatter or import sorter instead of an agent when a
task title asks for one, and completed the task without checking its
completion signals. A task that declares completion signals now always goes
to an agent.
