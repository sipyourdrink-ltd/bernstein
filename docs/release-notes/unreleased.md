# Unreleased

Changes merged to `main` that are not yet part of a tagged release. Each
tagged release has its own page in this directory; this page carries what has
landed since the newest one.

Cutting a version empties this page: every entry the tag ships moves onto that
version's page in the release PR itself. `tests/unit/test_unreleased_notes_rotation.py`
holds the page to that — an entry naming an issue or PR a tagged release page
already documents fails the build. An entry that cites released work as context
rather than as its own attribution is exempted by hand there, with the reason.

## Agent Manifest 0.2 composition exports

The optional manifest exporter now uses the pinned 0.15.0 SDK and emits
`manifest.cose` with the upstream 0.2 COSE Sign1 contract. Signing stays behind
the existing Ed25519 custody adapter. Retained 0.1 JSON availability companions
remain verifiable. Composition-only exports still require nine explicit
unbound reasons and remain `INCOMPLETE`; prompt-hash mismatch and strict
runtime appraisal semantics are unchanged. The exporter remains opt-in and
does not grant admission or runtime authority.
