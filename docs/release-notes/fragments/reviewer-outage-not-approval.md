## A model review that did not take place is no longer an approval

When a reviewer model could not be reached, or its reply could not be read,
the review pipeline, the `intent_verification` gate and the cross-model
verifier recorded an approval. They now report `inconclusive`.

`bernstein review --pipeline` exits 1 in that case. It still approves when
enough other reviewers do, and it always names the reviews that are missing.

A required `intent_verification` gate and a cross-model review that blocks on
issues now hold the task, and no fix task is created. If you use either of
them, a provider outage or a rejected key stops work that used to go through.
A missing key already stopped it; it is now reported as `inconclusive` instead
of an error. A held task repeats the agent's work, not only the review: with
the default limits a long outage can cost up to five full agent runs for one
task. To let tasks continue without the review, make the
`intent_verification` gate optional.

Receipts that earlier versions signed during an outage say `approve`. They
cannot be told apart from receipts of real reviews.
