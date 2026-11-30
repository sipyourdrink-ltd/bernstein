## Harden ACP session journal containment, streaming read bounds, and canonical binary appends

Hardens `EventJournal` and ACP `session/load` / `session/prompt` journal resolution against link following, ancestor swaps, and unbounded reads.

- Pins canonical `.sdd/runs/<run_id>` directory names, walks `.sdd -> runs -> <run_id> -> journal.jsonl` through `O_DIRECTORY | O_NOFOLLOW`-anchored descriptors on POSIX, and refuses symlinks, Windows directory junctions, `FILE_ATTRIBUTE_REPARSE_POINT` entries (including OneDrive or storage-deduplication reparse points under `.sdd/runs/`), hardlinks (`st_nlink != 1`), and non-regular files (`UnsafeJournalError`).
- Enforces a streaming 64 MiB read ceiling (`MAX_JOURNAL_READ_BYTES`) on ACP `session/load` projection (`RESOURCE_NOT_FOUND` when exceeded) and strict `EventJournal.resume`, while preserving unbounded reads for non-ACP `EventJournal.resume` callers unless `max_bytes` is explicitly supplied.
- Writes journal rows in unbuffered binary append mode with canonical LF (`\n`) line endings across all platforms (including Windows).
