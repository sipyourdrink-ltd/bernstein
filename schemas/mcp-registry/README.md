# MCP Registry schema

`2025-12-11/server.schema.json` is the unmodified released schema fetched from
<https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json>
on 2026-12-17. SHA-256:
`3fba09590c99f61735d234822279f4223fab9e300c0a81e81c91ab62a4114de0`.

The official [registry schema changelog](https://github.com/modelcontextprotocol/registry/blob/main/docs/reference/server-json/CHANGELOG.md)
still identifies 2025-12-11 as the latest released version; later work is marked
Draft. The schema is kept offline for tests of the actual root `server.json`
submitted by the release workflow. Upstream licensing is preserved in `LICENSE`.

This is distinct from the historical `mcp-registry` output of
`bernstein a2a publish`, which is a private Bernstein proof wrapper. That wrapper
is not submitted to the official registry and must not be treated as its
`server.json` contract. Namespace authentication, package ownership, and registry
service policy remain separate checks at publication time.
