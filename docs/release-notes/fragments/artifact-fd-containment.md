## Bind task artifact ingestion to workspace-contained file descriptors

`load_artifact()` now opens `artifact_output_path(task)` (`.sdd/outbox/<task-id>/artifact` or the task's declared relative `output_path`) through a step-by-step `O_NOFOLLOW` / `O_DIRECTORY` descriptor walk rooted at an `O_NOFOLLOW`-anchored workdir descriptor instead of following unanchored path-based reads.

- Refuses symlinked workdir roots, symlinks escaping the workdir, walks exceeding bounded hop (`MAX_SYMLINK_HOPS`), directory-depth (`MAX_CONTAINED_DEPTH`), or resolution-step (`MAX_CONTAINED_STEPS`) ceilings, cross-device targets, FIFOs/devices (`O_NONBLOCK` + `fstat`), oversized artifacts (`max_bytes`), and files mutated during read, plus best-effort `st_nlink > 1` hardlink checks.
- Preserves within-workdir relative and absolute symlinks while surfacing refusals as `ArtifactCompletionError` without leaking target file bytes.
