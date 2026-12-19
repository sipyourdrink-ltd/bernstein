## Inline goals and saved plans retain the selected seed policy

Bernstein keeps the selected seed's evolution, gate, routing and concurrency
settings during startup and recovery. Only `--from-plan` accepts an omitted
seed goal. An invalid or unreadable seed stops startup before cleanup or
agent launch (#6642, #6604).
