CLI status output retains alerts, task states and agent states when color is
disabled or output is redirected. The plain-text expert view includes all tasks and keeps
literal titles intact. Doctor rows use the words `PASS` and `FAIL`, including
on terminals that cannot display checkmark glyphs. JSON fields, probe behavior
and exit codes are unchanged.
