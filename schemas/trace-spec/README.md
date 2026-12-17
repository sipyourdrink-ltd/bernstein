# Vendored TRACE schema

JSON Schema for the TRACE Trust Record format, vendored verbatim so trust-record
validation never fetches anything at load time (air-gap deploys validate offline
against these exact bytes).

| File | Validates |
|---|---|
| `0.2/trace-v0.2.json` | a TRACE v0.2 Trust Record (execution or aggregate) |

- Source: [agentrust-trace v0.11.0](https://github.com/agentrust-io/trace-spec/releases/tag/v0.11.0)
  (`src/agentrust_trace/schema/trace-v0.2.json`)
- Spec version: 0.2
- Retrieved: 2026-12-17 (upstream commit `7d8df347ada4ce84356640c9252ea2cc1d467b58`)
- SHA-256: `83d1d2a8cb23357d1b036f3d40dda66771c0bc92c6867544341e0c34ab3df4e8`
- Exact source: https://raw.githubusercontent.com/agentrust-io/trace-spec/7d8df347ada4ce84356640c9252ea2cc1d467b58/src/agentrust_trace/schema/trace-v0.2.json

Do not hand-edit this file. A maintenance update within spec version 0.2
refreshes the exact upstream bytes and provenance together. To move to a newer
spec version, vendor it as a new `schemas/trace-spec/<version>/` directory and
update the generator and tests to pin it explicitly. Version 0.2 remains the
current published Developer Preview; the proposed 0.3 profile is not enabled.

## Conformance harness (issue #4764)

`tests/unit/test_trust_record_conformance.py` validates every committed vector
under `tests/fixtures/trust-record-vectors/` against this schema with
`jsonschema`, round-trips each through `bernstein.core.observability.trust_record`'s
`sign_trust_record`/`verify_trust_record` pair, and (when the optional
`agentrust-trace-tests` conformance CLI is resolvable) additionally runs the
upstream executable suite:

```
uv run --with agentrust-trace-tests==0.6.2 trace-tests verify \
    --record tests/fixtures/trust-record-vectors/<name>.json \
    --level 0 --max-age 999999999999
```

(`--max-age` set high because the fixture vectors are signed under a frozen
2023-11-14 clock, not wall-clock time -- see
`tests/fixtures/trust-record-vectors/_build_trust_record_vectors.py`.) Result at
the 2026-12-17 refresh: `PASS (15 checks, 3 skipped)` for all seven vectors with
the published `agentrust-trace-tests==0.6.2` suite. The skips are optional policy
bundle resolution, optional appraisal policy reference, and an affirming
appraisal requirement that applies above Level 0. They are not failed checks.
The test resolves this exact CLI through `uv run --with`, which may need network
access; it is skipped, not failed, when resolution is unavailable. The separate
conformance workflow requires the CLI and runs every committed vector.
