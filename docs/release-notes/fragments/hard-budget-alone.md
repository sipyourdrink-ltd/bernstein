## `--hard-budget` stops the run without a soft budget

With `--hard-budget` alone, or below a higher `--budget`, reaching the hard cap
did not stop anything: new agents kept starting and running ones were not shut
down. The hard cap now stops spawning and fires the kill switch on its own, and
the log and notifications name the cap that was reached.
