## Verify the opened file before ingesting task artifacts

Artifact completion reads regular files beneath the task work directory and
limits each artifact to 64 MiB. On platforms with descriptor-relative file
operations, the reader anchors traversal to the work directory and verifies
the file before and after reading. Relative and absolute symlinks within
the work directory remain supported.

On platforms without descriptor-relative traversal, including Windows,
the compatibility reader checks the resolved path and the opened file.
Set `BERNSTEIN_STRICT_ARTIFACT_CONTAINMENT=1` to refuse artifact ingestion
when descriptor-relative traversal is unavailable.

Backport of [#8275](https://github.com/sipyourdrink-ltd/bernstein/pull/8275)
for [GHSA-29x2-w6vh-ggqm](https://github.com/sipyourdrink-ltd/bernstein/security/advisories/GHSA-29x2-w6vh-ggqm).
