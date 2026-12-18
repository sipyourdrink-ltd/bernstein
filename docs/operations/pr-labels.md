# Pull request labels

`.github/workflows/pr-labels.yml` owns the path and size labels. It uses the
existing `.github/labeler.yml` rules and `scripts/pr_label_metadata.py` for size.
Neither trigger executes pull request code or posts comments.

Normal pull request events apply labels automatically. A manual dispatch targets
one explicit open PR and its complete current head SHA. Run a bounded, reviewed
list as separate dispatches so each PR retains its own concurrency group.

```sh
gh workflow run pr-labels.yml --repo OWNER/REPO --ref main \
  -f pr_number=123 -f expected_head=FULL_CURRENT_HEAD_SHA -f apply=false
```

The default `apply=false` reports the size plan without label writes. After
checking that plan and the canonical path rules, repeat with `apply=true`.
Inspect the workflow result and labels afterward; a successful dispatch request
does not prove that labels were applied. Re-read the PR after a changed-head or
pagination hold. Do not retitle, close/reopen, or push a synthetic commit just to
trigger labeling. Historical startup-failed runs can remain non-retryable.

When a reviewed plan needs only size changes and the path rules cannot represent
an existing semantic label, use `-f size_only=true` on the manual dispatch.
That mode skips the path labeler and preserves its current labels. Normal PR
events still run both owners, and the default manual scope still includes both.

Size uses additions plus deletions and the previous strict cutoffs: fewer than
10 changes is `size/xs`, fewer than 100 is `size/s`, fewer than 500 is `size/m`,
fewer than 1000 is `size/l`, and 1000 or more is `size/xl`. Root `package-lock.json`,
`yarn.lock`, `pnpm-lock.yaml`, and full paths matching `*.lock` are ignored.
Nested `package-lock.json` files still count. A partial count at or above 1000
can establish XL; an incomplete smaller count holds. XL is silent.

The helper adds the selected size before removing only stale labels from the
five-label size family. Other labels are preserved. It checks the current open
state, repository, head and base before writes and verifies the final labels.
The path labeler retains `sync-labels: true`; its existing rule ownership is
unchanged. Dependency paths cover root and nested Python project/requirements
files, `uv.lock`, `package.json`, and `package-lock.json`. Workflow-only action updates
are not inferred to be dependencies from their paths; those need a separate
verified semantic decision.

GitHub Actions event policies must allow the intended events for this exact
workflow path: `pull_request_target` and, when manual dispatch is needed,
`workflow_dispatch`. Preserve unrelated event and actor restrictions. Configure
this through the repository's Actions Policies settings or the documented
[Actions policies API](https://docs.github.com/en/rest/actions/policies).
Do not use a repository-wide event exception. Manual execution is restricted to
`main`; checkout uses the trusted workflow revision, never the PR head.

Focused validation:

```sh
uv run python scripts/run_tests.py --parallel 1 tests/unit/scripts/test_pr_label_metadata.py
```
