## Checks read every changed line, whatever `.gitattributes` says

Rules, policies, the secret scan of running agents, the janitor's guardrails and
judge, the model reviews, the dead-code check, the blast-radius ceiling and
`bernstein security-review` read the text of a git diff. For a file that
`.gitattributes` marks as binary, or gives a converter, git leaves the changed
lines out, so these checks did not see them. They now read every file as text.

The settings of git no longer change what these checks read. `color.ui=always`,
for example, left rules and guardrails without a single changed line, and
`diff.srcPrefix` gave them wrong file names. The merge gate and the scope check
now also see a submodule that `diff.ignoreSubmodules` hides.

A carriage return, a form feed or a similar character inside a changed line no
longer hides the rest of that line from rules, policies, guardrails and the
dead-code check. Rules, the license check and the check for large deletions no
longer skip a changed line that git prints like a file header, such as an added
line that starts with `++`, and such a line can no longer make the import
boundaries or the readme reminder look at the wrong file.

Rules, policies and import boundaries read a file whatever its name is. Before,
a rule with `files` missed `my file.py` and `café.py`, and a policy saw no
content for the second. A rule checks a renamed file under both names.

A tag with the name of the base branch no longer changes what rules and policies
compare with.

The janitor's guardrails read the whole diff instead of its first 10,000
characters, so they can find more in a long one. The limit remains for the judge's
prompt.

The janitor also reads a merge commit that names the task; before, one without
conflicts looked empty. It reads what the branch had at that point and the main
line had not, so an agent that merges the main line into its branch is not judged
by the work of others.

Files that really are binary are therefore read too, and a pattern can match in
one: limit a rule with `files` or `exclude` where that is not wanted. Reviews
with a length limit read such files last.

If git cannot produce the diff, for example because of a file above 1 GB or a
broken setting, a `forbidden_pattern` rule now counts as violated,
`bernstein policy check` fails with the reason and the janitor rejects the task.
The janitor also rejects it when git cannot open the repository at all.
For rules and policies, this includes a directory that is no git repository. A
secret scan of a running agent that could not run is logged.
