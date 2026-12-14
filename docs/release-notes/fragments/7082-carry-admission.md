## Restrict operator writes on carry branches

Manual major and minor releases on `fleet/carry-*` run their checks in a
read-only preview. Operators can review the proposed release with `dry_run`.
The release workflow refuses to open a bump PR from a carry branch. Run
cleanup and Dependabot auto-merge also reject carry branches at job admission.
