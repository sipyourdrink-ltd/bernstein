## Volunteer runs report a spent time budget as the reason for a refusal

If the time budget of a volunteer run ran out while the base commit was being
read, the run was refused with `base_commit_unreadable`, as if the repository
had no readable commit. The reason is now `budget_exhausted`.
