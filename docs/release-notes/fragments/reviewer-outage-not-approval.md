## A model review that did not take place is no longer an approval

When a reviewer model could not be reached, or its reply could not be read,
the review pipeline, the `intent_verification` gate and the cross-model
verifier recorded an approval. They now report `inconclusive`.

`bernstein review --pipeline` exits 1 in that case and names the missing
reviews; it still approves when enough other reviewers do. A required
`intent_verification` gate and a cross-model review with `block_on_issues`
hold the task, and no fix task is created. If you use either of them, a
reviewer outage or a missing API key now stops work that used to go through.
To let the task continue without a review, make the gate optional or turn
`block_on_issues` off.
