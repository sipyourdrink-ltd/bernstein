# OASF publication fixtures

`record-1.2.0.schema.json` is the unmodified JSON Schema returned by the official
OASF server at <https://schema.oasf.outshift.com/schema/1.2.0/objects/record> on
2026-12-17. It is used offline; tests do not call the schema server.

- Schema release: <https://github.com/agntcy/oasf/releases/tag/v1.2.0>
- [Schema release commit](https://github.com/agntcy/oasf/commit/3e7d9c990e8f09161cb7a1a1539abc504deb135e)
- SHA-256: `b6cf9dd8f76732b274f4b6515187330ab7d74b3557ed39f252f5d334293c4092`
- Upstream license and notice are preserved beside the schema.

The fixture includes the complete upstream taxonomy. In particular, the
projected skills use IDs `70906` (agentic workflow orchestration), `70901`
(multi-agent coordination), and `60701` (code review). Tests validate the emitted
record against this schema, rather than only checking the local builder against
its own verifier.

The [locator definition](https://github.com/agntcy/oasf/blob/v1.2.0/schema/objects/locator.json)
requires URLs. The generated schema checks only the string type for individual
entries, so separate tests cover malformed endpoint URLs.

`legacy-0.3.1-publication.json` was produced by Bernstein source
`52d61740900e02ad921e145f21a1839f58e4c324` with generated test signing keys,
`created_at=1`, and no expiry. It contains only public keys and signatures.
It pins compatibility with previously saved private projections; the historical
`0.3.1` label did not describe an OASF-conformant record. New publications must
not emit that shape.
