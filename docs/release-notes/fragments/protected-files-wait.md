## Changes to CI workflows and project rules wait for your approval

Agent work that changes `.github/` or `.bernstein/` now waits for
`bernstein approve` in every approval mode, `auto` included. A file moved into
or out of these directories counts too. `bernstein pending` names the commit
and the files. With `approval: pr` the question comes before the branch is
pushed.

Removing the run configuration waits for you as well. A local merge still
refuses to add or change it.

**Upgrading:** an unattended run that changes these files waits at such a task
for an hour, or `timeout_hours` of an approval workflow, and then goes on
without its work. A script that approves every
pending task should skip those with a `prompt`.
