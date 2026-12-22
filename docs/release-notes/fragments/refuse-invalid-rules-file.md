## A typo in `rules.yaml` stops the run instead of turning a rule off

A rule with a typo in its `type` or in the name of a required field, or with a
regex that does not compile, used to be turned off with only a log warning. With
a wrong `severity` value the rule reported a violation but did not block the
merge. A file that did not parse turned off every rule. `bernstein run` now
lists these mistakes and does not start. If the file breaks during a run, merges
are blocked until it is corrected.

A misspelled optional field, such as `files` or `exclude`, is still not
reported. The rule runs with the default for that field.

**Upgrading:** a file that has been running with such a mistake stops the next
run until you correct it.
