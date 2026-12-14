## A finished node keeps its checkpoint when a sibling in its layer is interrupted

The runner now writes each node checkpoint as that node finishes, rather than
after every node in its layer has joined. A kill while a sibling in the same
layer is still running keeps the record of the node that already completed, so
`bernstein workflow resume` does not repeat its side effects.
