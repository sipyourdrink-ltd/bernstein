## Docs mark three unread bernstein.yaml blocks as planned

The context-compaction, audit-log and federation guides showed `compaction`,
`audit_export` and `federation` blocks in `bernstein.yaml` as working
configuration. No code reads any of them: the seed parser skips each with
`Ignoring unknown top-level key`, so copying the example changed nothing.
Each guide now marks its block as a planned surface and says what runs today
(#7067, thanks @LangerSword for the original reproduction).
