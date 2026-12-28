# Agent Manifest composition export boundary

`core/security/agent_manifest_export.py` owns declarations, upstream schema
validation, prompt hashing, custody signing, availability companion binding
and fresh per-hop storage. The SDK is imported only by the export operation;
`agent-manifest==0.15.0` is an optional, hash-locked dependency. New exports
are version `0.2` COSE Sign1 envelopes; their payload and envelope are checked
by the pinned SDK. The existing custody `sign(bytes)` API signs the standard
COSE structure without exporting private keys. Historical `0.1` JSON
availability companions remain readable.

`AgentSpawner.agent_manifest_exporter` is an optional callback. It receives
the session ID and composed prompt before backend launch, including on
resume. It returns only existing artifact-reference dictionaries; no upstream
manifest type enters the scheduler. `AgentSession.agent_manifest_references`
holds those references until `Orchestrator._record_spawned_events` appends
hop-scoped `artifact_produced` events. The existing Trust Record exporter
projects them without adding another reference relation or authority claim.

The current binding is deliberately the spawner composition, not a claim
about the complete adapter runtime. Nine other upstream slots stay explicitly
unbound. Root times, IDs, version, classification, key type and unavailable
reasons are operator declarations. The signed availability companion binds
the complete signed manifest digest and the exact unbound list; it does not
change the upstream schema or verifier verdict.

[Operator contract and slot mapping](../operations/agent-manifest.md).
