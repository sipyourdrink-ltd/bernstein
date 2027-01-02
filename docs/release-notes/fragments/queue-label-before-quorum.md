## The review label no longer waits for the review

Queue hygiene set `needs-committer-review` only after every required check had
passed, `quorum` included, so a pull request still waiting for its reviews never
got the label. It now ignores `quorum` there and requires `CI gate` and the
other required checks to have passed.
