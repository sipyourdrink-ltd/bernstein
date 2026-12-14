## Content hashes, supersession tombstones, and decision journaling in DuplicateGuard

- `DuplicateGuard` records the registering module and a SHA-256 implementation
  digest. Schema definitions hash identically across Python hash seeds.
  Nested sets and frozensets are canonicalized while sequence order and nested
  dataclass types in unordered metadata are retained.
  Callers with process-specific object representations can provide an explicit
  `content_hash`. Previously recorded digests remain in their original rows.
- Added `SupersededRegistrationError(ImportError, ValueError)`,
  `DuplicateGuard.supersede()`, and `mark_superseded_module()` so retired ids
  and modules fail closed at import or registration time while naming the
  canonical replacement id.
- Recorded every registry mutation (`register`, `unregister`, `supersede`) as a
  `RegistryDecisionRecord` with optional append-only JSONL persistence
  (`journal_path` / `attach_journal()`, `load_decision_journal()`, and
  `reconstruct_registry_state()`).
  With a journal attached, a write failure leaves the guard's entries and decision
  history available for retry. Reattaching a path in the same guard instance
  appends only decisions made since its last use. Replay reconstructs the active
  entries for a single registry from its decisions. The default guard keeps its
  history in memory.
- Migrated `core.trigger_sources.registry.Registry` and
  `core.protocols.schema_registry.SchemaRegistry` onto `DuplicateGuard` and
  forwarded `implementation=` in `AgentRegistry.register_definition()`.
  Programmatic agent registration and removal serialize their updates to the
  definition map and decision guard.
  Refs #5104.
