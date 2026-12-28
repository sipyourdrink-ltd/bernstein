## The trunk-health check no longer calls an undecided sample healthy

The check needed 10 full CI runs on `main` within 24 hours. Since October `main`
has not produced that many, so the check reached no verdict and still logged
"Trunk healthy". It now judges the newest 10 full runs that passed or failed
within the last 96 hours, needs at least five, and marks `main` as unstable when
the newest two both failed, which fails the `PR policy` check on pull requests.
With fewer runs, or while the newest run is being re-run, it reports that health
is undecided; after a single failed run it reports that `main` is not healthy but
does not mark it unstable.
