## `.gitattributes` no longer hides changed lines from checks

Rules, policies, the secret scan of running agents, the janitor's guardrails and
judge, the model reviews, the dead-code check, the blast-radius ceiling and
`bernstein security-review` read the text of a git diff. For a file that
`.gitattributes` marks as binary, or gives a converter, git leaves the changed
lines out, so these checks did not see them. They now read every file as text.

Valid settings of git no longer change what these checks read. `color.ui=always`,
for example, left rules and guardrails without a single changed line, and
`diff.srcPrefix` gave them wrong file names. The merge gate and the scope check
now also see a submodule that `diff.ignoreSubmodules` hides.

These checks and the merge ignore replacement refs (`git replace`) and the old
`info/grafts` file. Both make git show other content or another history than the
commits have, so a check could read something else than what was merged. If you
use them to join an old history to a new one, the checks now see the real one.

A carriage return, a form feed or a similar character inside a changed line no
longer hides the rest of that line from rules, policies, guardrails and the
dead-code check. Rules, the license check and the check for large deletions no
longer skip a changed line that git prints like a file header, such as an added
line that starts with `++`, and such a line can no longer make the import
boundaries or the readme reminder look at the wrong file.

Rules, policies and import boundaries read a file whatever its name is. Before,
a rule with `files` missed `my file.py` and `café.py`, and a policy saw no
content for the second. A rule checks a renamed file under both names. Rules
still read added lines only: moving an unchanged file to a place where a rule
applies is not checked.

If the base branch exists locally, a tag with the same name no longer changes what
rules and policies compare with. Without a local `main`, rules read only the last
commit, as before.

The janitor's guardrails read the whole diff of the commits that name the task, at
most the newest 50, instead of its first 10,000 characters. So they can find more
in a long one. The limit remains for the judge's prompt. If git cannot search the
commits, the janitor rejects the task. Before, it went on as if none named it.

The janitor also reads a merge commit that names the task; before, one without
conflicts looked empty. Such a commit is charged with everything it brings in that
the run branch did not have. This can include changes of the main line or of other
tasks:

- the agent merges a main line that is ahead of the run branch;
- several tasks share a branch, as in a batch;
- the work is judged without a merge preview, or lands by fast-forward.

If a task is rejected in the first case, bring the run branch up to date before the
agent merges the main line. That does not help in the other two.

Files that really are binary are now read as text too, and a pattern can match in
one: limit a rule with `files` or `exclude` where that is not wanted. Reviews
with a length limit read such files last.

If git cannot produce the diff, for example because of a file above 1 GB or a
broken setting, a `forbidden_pattern` rule now counts as violated,
`bernstein policy check` fails with the reason and the janitor rejects the task.
The janitor also rejects it when git cannot open the repository at all.
For rules and policies, this includes a directory that is no git repository. A
secret scan of a running agent that could not run is logged.
