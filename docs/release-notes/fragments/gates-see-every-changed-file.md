## Quality gates no longer skip a changed file because of its name

A quality gate with the condition `python_changed` or `any_changed` runs only if
the task changed such a file. Git prints some names in quotes, for example
`café.py` or a name with a tab, and the gates then took the file for a missing one.
If the task changed nothing else, the gate was skipped. The gates now read every
name as it is, also one that starts with a space.

If the base branch exists locally, a tag with the same name no longer changes what
the gates compare with. This applies to the list of changed files, to the check for
merge conflicts and to the baselines for coverage, benchmarks and complexity. A tag
called `main` also no longer stands in for a missing branch `main`: the gates then
compare with the branch that is checked out, as they do without the tag. If no branch
is checked out either, the list of changed files is unknown. Then no gate is skipped
because of its condition, but gates that need the file names, such as the check for
merge conflicts and the coverage comparison, still skip, as before.

A gate that was skipped before can now run and fail. If the task names its own
files, the gates still look at those only.
