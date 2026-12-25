## Live token totals count every record

The token monitor reads each agent's usage file on every tick but stored the
total only when it took a growth sample, at most once every 30 seconds. Usage
read between two samples was dropped from the next total, so live totals were too
low. Every record now counts. Token limits that use the live total, such as the
runaway stop and the per-task token budget, can therefore act earlier than
before.
