# Unreleased

- The operator-hosted MCP Streamable HTTP transport now serves the
  `2026-07-28` per-request protocol through the official Python SDK while
  retaining legacy handshake clients. Modern discovery, identity/result
  metadata and cache hints share the existing authentication, tool approval,
  cost and audit handlers. Proxies must forward `MCP-Protocol-Version`,
  `Mcp-Method` and `Mcp-Name`. Accepted notifications return HTTP 202;
  unsupported standalone GET streams return HTTP 405.

Changes merged to `main` that are not yet part of a tagged release. Each
tagged release has its own page in this directory; this page carries what has
landed since the newest one.

Cutting a version empties this page: every entry the tag ships moves onto that
version's page in the release PR itself. `tests/unit/test_unreleased_notes_rotation.py`
holds the page to that — an entry naming an issue or PR a tagged release page
already documents fails the build. An entry that cites released work as context
rather than as its own attribution is exempted by hand there, with the reason.
