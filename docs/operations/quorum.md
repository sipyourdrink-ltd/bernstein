# Review quorum operations

The [review charter](../governance/review-charter.md) remains the authority.
`scripts/quorum_check.py` evaluates current-head reviews against the base
branch's roster and ownership rules; a green checker is not a replacement for
the charter.

## Independent maintainer reviews

For protected-path automation PRs and every PR opened by the workflow account,
the required maintainer approval counts only when the maintainer is not a known
author, co-author or material committer/pusher on that change. The same
exclusion applies to the additional maintainer approval required for a large
ordinary PR. An otherwise current approval from a writer leaves the PR held;
it does not create a substitute reviewer or lower the required quorum.

Keep the required reviewer out of material commits on a future bot PR. The
bot or another independent contributor can make the fixes. If no eligible
required reviewer remains, leave the PR held for a separately authorized
governance decision. Do not use another account, proxy approval or a roster
edit to manufacture independence.

The existing exception for a base-only merge or rewrite applies only when the
checker proves the net diff unchanged. Unknown comparison provenance keeps
the contributor classified as a writer. Automatic checks use known provenance;
the charter still binds relationships the API cannot establish.

A Draft's neutral result does not establish readiness or authorize queue
arming. Current-base policy, standing objections, the 72-hour governance
window and the normal merge queue still apply. The maintainer's own-change
charter exception and ordinary quorum thresholds are unchanged.

## When GitHub does not answer

A call that fails with a server error, loses its connection or hangs is made
again up to four times, after 5, 15, 30 and 60 seconds. No retry starts later
than 160 seconds into the run, so retries alone cannot use up the job's five
minutes. A 4xx answer is final and is not asked for again. Each failed call
leaves a line in the job log with the error `gh` reported.

If the pull request, its files, its reviews or its commits still cannot be
read, the check fails without a verdict table. The same happens if the last
attempt at any call hangs. Such a failure says nothing about the reviews. Once
GitHub answers again, re-run the check, or put the pull request back in the
merge queue if it was removed.

If only a comparison of two revisions or the list of force pushes still ends in
an error, there is a verdict. It treats the net diff as changed, as section 3
of the charter says.
